from __future__ import annotations

import asyncio
import hashlib
import html
import ipaddress
import inspect
import json
import logging
import re
import sqlite3
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urljoin, urlparse

import httpx
from fastapi import APIRouter, BackgroundTasks, HTTPException, Query

from freehire_module import _experience_fields

try:
    from ats_scrapers import find_company as _ats_scrapers_find_company
except ImportError:
    _ats_scrapers_find_company = None

try:
    from ats_scrapers import search as _ats_scrapers_search
except ImportError:
    _ats_scrapers_search = None

try:
    from playwright.async_api import Error as PlaywrightError  # type: ignore[reportMissingImports]
    from playwright.async_api import async_playwright  # type: ignore[reportMissingImports]
except ImportError:
    async_playwright = None

    class PlaywrightError(Exception):
        pass

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "ats_finder.db"
WAYBACK_CDX_URL = "https://web.archive.org/cdx/search/cdx"
WAYBACK_HEADERS = {
    "Accept": "application/json",
    "User-Agent": "ATS-Project-Fetcher/1.0 (+https://github.com/local/ats-project)",
}
DEFAULT_SOURCES = "yc,hn,dotai"
LETTER_CYCLE = list("ABCDEFGHIJKLMNOPQRSTUVWXYZ") + ["0-9"]
CAREER_PATHS = ("/careers", "/jobs", "/join-us")
CAREER_LINK_TERMS = ("career", "jobs", "hiring", "join-us")
NON_JOB_PATHS = {
    "blog", "blogs", "news", "press", "press-releases", "customers",
    "customer", "case-studies", "product", "products", "solutions",
}
IGNORED_PAGE_TAGS = {"script", "style", "noscript", "svg", "header", "nav", "footer"}
SUPPORTED_ATS_DOMAINS = (
    "greenhouse.io", "ashbyhq.com", "lever.co", "smartrecruiters.com",
    "workable.com", "recruitee.com", "keka.com", "zohorecruit.in",
    "kula.ai", "darwinbox.in", "darwinbox.com", "pinpointhq.com",
    "bamboohr.com", "breezy.hr", "teamtailor.com",
    "myworkdayjobs.com", "successfactors.com", "successfactors.eu", "taleo.net",
)
ATS_API_PROVIDERS = {
    "greenhouse", "ashby", "lever", "workable", "smartrecruiters",
    "pinpoint", "breezy", "bamboohr", "teamtailor", "workday",
}
AGGREGATOR_DOMAINS = (
    "linkedin.com", "naukri.com", "indeed.com", "glassdoor.com",
    "freehire.me", "remoteok.com", "arbeitnow.com", "himalayas.app",
    "remotive.com",
)
LEGAL_SUFFIXES = {
    "inc", "llc", "ltd", "pvt", "private", "limited", "corp",
    "corporation", "technologies", "labs",
}
CLEARBIT_URL = "https://autocomplete.clearbit.com/v1/companies/suggest"
SOCIAL_DOMAINS = (
    "linkedin.com", "twitter.com", "x.com", "facebook.com", "instagram.com",
    "youtube.com", "tiktok.com", "threads.net", "reddit.com",
    "news.ycombinator.com", "ycombinator.com", "github.com",
)
_COMPANY_TERMS = (
    "ai", "genai", "gen ai", "generative ai", "llm", "llms",
    "large language model", "machine learning", "ml", "nlp",
    "agent", "agentic", "data",
)
_JOB_TERMS = (
    "ai", "genai", "gen ai", "generative ai", "agentic", "agent",
    "llm", "llms", "large language model", "machine learning", "ml",
    "nlp", "natural language", "forward deployed", "fde",
)
_AI_TEXT_PATTERN = re.compile(
    r"\b(?:ai|gen\s?ai|genai|generative\s+ai|llms?|large\s+language\s+models?|"
    r"machine\s+learning|ml|nlp|natural\s+language|data|agentic|agents?|"
    r"forward[-\s]+deployed|fde)\b",
    re.I,
)
_RAW_URL_PATTERN = re.compile(r"https?://[^\s<>\"']+", re.I)
_JOB_PATH_SEGMENTS = {
    "job", "jobs", "career", "careers", "position", "positions",
    "opening", "openings", "role", "roles",
}
_JOB_PATH_PLACEHOLDERS = {"jobs", "careers", "positions", "openings", "roles", "all"}
_JOB_ID_RE = re.compile(r"(?:\d{3,}|[0-9a-f]{8}-[0-9a-f-]{20,})", re.I)
_JOB_TITLE_RE = re.compile(
    r"\b(?:engineer|developer|researcher|scientist|manager|lead|architect|"
    r"intern|analyst|specialist|designer|director|vp|head\s+of|executive|"
    r"recruiter|consultant|coordinator|representative|administrator|officer|"
    r"accountant|technician|operator|counsel|fde)\b",
    re.I,
)
_JOB_CODE_RE = re.compile(r"[{}]|\bfunction\b|\bconst\s|\bvar\s|\bdocument\.|=>", re.I)
_MARKETING_TITLE_RE = re.compile(
    r"\b(?:humans?\s+of|our\s+(?:mission|story|product|solutions?)|meet\s+the\s+team|"
    r"join\s+(?:us|our\s+team)|we(?:'re|\s+are)\s+looking\s+for|learn\s+more|read\s+more|"
    r"discover\s+our|explore\s+our|trusted\s+by|help\s+us\s+build|supercharge|"
    r"next[- ]generation|pre[- ]built|smarter\s+workflows|on[- ]demand|ready\s+to\s+deploy|"
    r"at\s+AI\s+speed|surrogate\s+models|access\s+elastic\s+compute|"
    r"build\s*(?:&|and)\s*deploy)\b|embed\s+.{1,60}\s+into|"
    r"\b(?:will|would|can)\s+(?:help|build|deploy|transform|make|empower|accelerate|"
    r"approve|power|scale|change|deliver)\b",
    re.I,
)
_JOB_METADATA_RE = re.compile(
    r"\b(?:apply(?:\s+now)?|full[- ]time|part[- ]time|remote|hybrid|on[- ]site|"
    r"united\s+states|new\s+york\s+city|washington\s+d\.?c\.?|s(?:[ãa]|.{1,2})o\s+paulo|"
    r"new\s+remote|mumbai|bengaluru|bangalore|hyderabad|north\s+america|paris|us)\b",
    re.I,
)
_LOCATION_PROSE_PREFIX_RE = re.compile(
    r"^\s*(?:this\s+is|we\s+are|you\s+will|join|about)\b",
    re.I,
)
_LOCATION_PLACE_NAMES = (
    "New York City", "San Francisco", "Los Angeles", "San Diego",
    "Mountain View", "Palo Alto", "Menlo Park", "Mexico City",
    "Buenos Aires", "Sao Paulo", "Hong Kong", "New Delhi",
    "Bengaluru", "Bangalore", "Hyderabad", "Gurugram", "Gurgaon",
    "Singapore", "Tokyo", "London", "Paris", "Berlin", "Amsterdam",
    "Dublin", "Toronto", "Vancouver", "Seattle", "Boston", "Chicago",
    "Austin", "Denver", "Miami", "Mumbai", "Pune", "Chennai", "Delhi",
    "Taipei", "Seoul", "Sydney", "Melbourne", "Zurich", "Stockholm",
    "Oslo", "Copenhagen", "Warsaw", "Helsinki", "Tel Aviv", "Dubai",
    "California", "Massachusetts", "Illinois", "Colorado", "Florida",
    "Oregon", "Virginia", "Ontario", "Quebec", "Canada", "Japan",
    "India", "Germany", "France", "Ireland", "Singapore", "Australia",
    "United States", "United Kingdom", "New South Wales", "Remote",
    "UK", "USA", "US",
)
_LOCATION_REGION_NAMES = (
    "New York", "California", "Massachusetts", "Illinois", "Colorado",
    "Florida", "Oregon", "Virginia", "Washington", "Texas", "Ontario",
    "Quebec", "British Columbia", "New South Wales", "United States",
    "United Kingdom", "Japan", "India", "Canada", "Germany", "France",
    "Ireland", "Singapore", "Australia", "UK", "USA", "US",
)
_LOCATION_PLACE_PATTERN = "|".join(
    re.escape(name) for name in sorted(_LOCATION_PLACE_NAMES, key=len, reverse=True)
)
_LOCATION_REGION_PATTERN = "|".join(
    re.escape(name) for name in sorted(_LOCATION_REGION_NAMES, key=len, reverse=True)
)
_TRAILING_TITLE_LOCATION_RE = re.compile(
    rf"^(?P<title>.+?)\s+(?P<place>{_LOCATION_PLACE_PATTERN})"
    rf"(?:,\s*(?P<region>{_LOCATION_REGION_PATTERN}))?$",
    re.I,
)
_KNOWN_LOCATION_RE = re.compile(rf"\b(?:{_LOCATION_PLACE_PATTERN})\b", re.I)
_logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/direct", tags=["direct_careers"])
sync_state: dict[str, Any] = {
    "running": False,
    "stage": "idle",
    "domains_found": 0,
    "pages_found": 0,
    "jobs_saved": 0,
    "auto_enabled": False,
    "interval_hours": 12,
    "last_run": None,
    "error": None,
    "companies_checked": 0,
    "companies_total": 0,
    "companies_synced": 0,
    "companies_failed": 0,
    "skipped_recent": 0,
    "skipped_dead": 0,
    "current_company": "",
    "operation": None,
    "stop_requested": False,
    "active_letter": "",
    "active_letter_total": 0,
}
_auto_task: asyncio.Task | None = None


class _PageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.anchors: list[tuple[str, str]] = []
        self.embedded_urls: list[str] = []
        self.jsonld: list[str] = []
        self.next_data: list[str] = []
        self.text_parts: list[str] = []
        self.title_parts: list[str] = []
        self._anchor_href: str | None = None
        self._anchor_text: list[str] = []
        self._anchor_primary_text: list[str] = []
        self._anchor_primary_tag: str | None = None
        self._anchor_has_primary = False
        self._blocked_tags: list[str] = []
        self._script_parts: list[str] | None = None
        self._script_kind: str | None = None
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attrs_dict = {key.lower(): value or "" for key, value in attrs}
        if self._blocked_tags:
            if tag in IGNORED_PAGE_TAGS:
                self._blocked_tags.append(tag)
            return
        if tag in IGNORED_PAGE_TAGS:
            self._blocked_tags.append(tag)
            if tag == "script":
                src = attrs_dict.get("src")
                if src:
                    self.embedded_urls.append(src)
                script_id = attrs_dict.get("id", "").lower()
                script_type = attrs_dict.get("type", "").lower()
                if script_id == "__next_data__":
                    self._script_kind = "next_data"
                    self._script_parts = []
                elif script_type.startswith("application/ld+json"):
                    self._script_kind = "jsonld"
                    self._script_parts = []
            return
        if tag == "a":
            self._anchor_href = attrs_dict.get("href", "")
            self._anchor_text = []
            self._anchor_primary_text = []
            self._anchor_primary_tag = None
            self._anchor_has_primary = False
        elif tag == "iframe":
            src = attrs_dict.get("src") or attrs_dict.get("data-src")
            if src:
                self.embedded_urls.append(src)
        elif tag == "title":
            self._in_title = True
        elif (
            self._anchor_href is not None
            and not self._anchor_has_primary
            and tag in {"p", "h1", "h2", "h3", "h4", "h5", "h6"}
        ):
            self._anchor_primary_tag = tag
            self._anchor_has_primary = True

    def handle_data(self, data: str) -> None:
        if self._blocked_tags:
            if self._script_parts is not None:
                self._script_parts.append(data)
            return
        self.text_parts.append(data)
        if self._anchor_href is not None:
            self._anchor_text.append(data)
            if self._anchor_primary_tag is not None:
                self._anchor_primary_text.append(data)
        if self._in_title:
            self.title_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if self._blocked_tags:
            if tag == "script" and self._script_parts is not None:
                content = "".join(self._script_parts)
                if self._script_kind == "next_data":
                    self.next_data.append(content)
                elif self._script_kind == "jsonld":
                    self.jsonld.append(content)
                self._script_parts = None
                self._script_kind = None
            for index in range(len(self._blocked_tags) - 1, -1, -1):
                if self._blocked_tags[index] == tag:
                    del self._blocked_tags[index:]
                    break
            return
        if tag == self._anchor_primary_tag:
            self._anchor_primary_tag = None
        if tag == "a" and self._anchor_href is not None:
            anchor_text = self._anchor_primary_text or self._anchor_text
            self.anchors.append((self._anchor_href, " ".join(anchor_text).strip()))
            self._anchor_href = None
            self._anchor_text = []
            self._anchor_primary_text = []
            self._anchor_has_primary = False
        elif tag == "title":
            self._in_title = False

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)


class _CommentTextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def _host_is_domain(host: str, domain: str) -> bool:
    return host == domain or host.endswith(f".{domain}")


def _is_filtered_domain(host: str) -> bool:
    return any(
        _host_is_domain(host, domain)
        for domain in (*SUPPORTED_ATS_DOMAINS, *SOCIAL_DOMAINS)
    )


def _is_non_career_url(value: Any) -> bool:
    try:
        parsed = urlparse(str(value or ""))
    except ValueError:
        return True
    host = (parsed.hostname or "").lower().rstrip(".")
    if _host_is_domain(host, "linkedin.com") and parsed.path.lower().startswith("/in/"):
        return True
    path_parts = {part for part in parsed.path.lower().split("/") if part}
    return bool(path_parts & NON_JOB_PATHS)


def _safe_url(value: str, *, allow_ats: bool = False) -> bool:
    try:
        parsed = urlparse(value)
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname or parsed.username:
        return False
    host = parsed.hostname.lower().rstrip(".")
    if (
        host in ("localhost",)
        or host.endswith((".localhost", ".local", ".internal"))
        or _is_non_career_url(value)
    ):
        return False
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        filtered = _is_filtered_domain(host)
        if filtered and not (allow_ats and _supported_ats_url(value)):
            return False
        return "." in host
    return address.is_global


def _normalize_job_title(value: Any) -> str:
    text = html.unescape(re.sub(r"<[^>]*>", " ", str(value or "")))
    text = " ".join(text.split())
    metadata = _JOB_METADATA_RE.search(text)
    if metadata and _JOB_TITLE_RE.search(text[:metadata.start()]):
        text = text[:metadata.start()].rstrip(" ,-|(")
    return text


def _split_trailing_title_location(title: str) -> tuple[str, str]:
    match = _TRAILING_TITLE_LOCATION_RE.fullmatch(title.strip())
    if not match:
        return title, ""
    cleaned_title = _normalize_job_title(match.group("title").rstrip(" ,-|("))
    if not _valid_job_title(cleaned_title):
        return title, ""
    location = match.group("place")
    if match.group("region"):
        location = f"{location}, {match.group('region')}"
    return cleaned_title, location


def _valid_job_title(value: Any) -> bool:
    title = _normalize_job_title(value)
    if len(title) < 4 or len(title) > 90:
        return False
    if _JOB_CODE_RE.search(title) or _MARKETING_TITLE_RE.search(title):
        return False
    metadata = _JOB_METADATA_RE.search(title)
    if metadata and _JOB_TITLE_RE.search(title[:metadata.start()]):
        return False
    if len(title.split()) > 12 or title.endswith((".", "!", "?")):
        return False
    return bool(_JOB_TITLE_RE.search(title))


def _is_job_detail_url(value: Any, *, allow_ats: bool = False) -> bool:
    try:
        parsed = urlparse(str(value or ""))
    except ValueError:
        return False
    url = str(value or "")
    if (
        parsed.scheme.lower() not in ("http", "https")
        or not parsed.hostname
        or _is_non_career_url(url)
        or not _safe_url(url, allow_ats=allow_ats)
    ):
        return False

    is_ats = _supported_ats_url(url)
    if is_ats and not allow_ats:
        return False
    parts = [part for part in parsed.path.lower().split("/") if part]
    for index, part in enumerate(parts[:-1]):
        if part in _JOB_PATH_SEGMENTS and parts[index + 1] not in _JOB_PATH_PLACEHOLDERS:
            return True
    query_id = re.search(r"(?:^|&)(?:gh_jid|job_?id)=([^&]+)", parsed.query, re.I)
    if query_id and _JOB_ID_RE.search(query_id.group(1)):
        return True
    if "apply" in parts and len(parts) >= 3 and _JOB_ID_RE.search(parts[-1]):
        return True
    if parts and _JOB_ID_RE.search(parts[-1]) and _JOB_TITLE_RE.search(parts[-1]):
        return True
    if is_ats and len(parts) >= 2:
        return parts[-1] not in {"jobs", "careers", "positions", "openings", "roles"}
    return False


def _ats_board_descriptor(value: str) -> tuple[str, str, str] | None:
    try:
        parsed = urlparse(value)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower().removeprefix("www.")
    parts = [part for part in parsed.path.split("/") if part]
    query = parse_qs(parsed.query)
    if _host_is_domain(host, "greenhouse.io"):
        slug = (
            (query.get("for") or [""])[0]
            if "embed" in parts
            else (parts[0] if parts else "")
        )
        safe_slug = quote(slug, safe="-._~")
        return ("greenhouse", slug, f"https://boards.greenhouse.io/{safe_slug}") if slug else None
    if host == "jobs.ashbyhq.com" and parts:
        return "ashby", parts[0], f"https://jobs.ashbyhq.com/{quote(parts[0], safe='-._~')}"
    if host == "jobs.lever.co" and parts:
        return "lever", parts[0], f"https://jobs.lever.co/{quote(parts[0], safe='-._~')}"
    if host == "apply.workable.com" and parts:
        return "workable", parts[0], f"https://apply.workable.com/{quote(parts[0], safe='-._~')}"
    providers = {
        "pinpointhq.com": "pinpoint",
        "breezy.hr": "breezy",
        "bamboohr.com": "bamboohr",
        "teamtailor.com": "teamtailor",
    }
    for suffix, provider in providers.items():
        if host.endswith(f".{suffix}"):
            slug = host[: -(len(suffix) + 1)]
            return provider, slug, f"https://{host}"
    if host in {"jobs.smartrecruiters.com", "careers.smartrecruiters.com"} and parts:
        return "smartrecruiters", parts[0], f"https://{host}/{parts[0]}"
    if _host_is_domain(host, "myworkdayjobs.com"):
        tenant = host.split(".", 1)[0]
        site = parts[0] if parts else "External"
        return "workday", tenant, f"https://{host}/{quote(site, safe='-._~')}"
    if _host_is_domain(host, "successfactors.com") or _host_is_domain(
        host, "successfactors.eu"
    ):
        return "successfactors", host, f"https://{host}/{parsed.path.lstrip('/')}"
    if _host_is_domain(host, "taleo.net"):
        return "taleo", host, f"https://{host}/{parsed.path.lstrip('/')}"
    return None


def _page_visible_text(page_text: str) -> str:
    parser = _PageParser()
    parser.feed(page_text)
    return " ".join(" ".join(parser.text_parts).split())


def _career_url(value: Any) -> str | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    url = raw if re.match(r"^https?://", raw, re.I) else f"https://{raw.lstrip('/')}"
    return url if _safe_url(url) else None


def _company_domain(value: Any) -> str | None:
    url = _career_url(value)
    if not url:
        return None
    host = (urlparse(url).hostname or "").lower().rstrip(".")
    labels = host.split(".")
    while len(labels) > 2 and labels[0] in {"www", "careers", "jobs"}:
        labels.pop(0)
    domain = ".".join(labels)
    if not domain or _is_filtered_domain(domain):
        return None
    return domain


def _has_term(text: str, terms: tuple[str, ...]) -> bool:
    return any(re.search(rf"\b{re.escape(term)}\b", text, re.I) for term in terms)


def _matching_job(title: str, description: str = "") -> bool:
    return bool(_AI_TEXT_PATTERN.search(f"{title} {description}"))


def _job_matches_ai(title: Any, description: Any = "", url: Any = "") -> bool:
    return _matching_job(str(title or ""), f"{description or ''} {url or ''}")


def _company_record(name: Any, website: Any, career_url: Any = None) -> tuple[str, str, str | None] | None:
    domain = _company_domain(website or career_url)
    if not domain:
        return None
    known_career_url = _career_url(career_url)
    company_name = str(name or "").strip() or domain
    return company_name, domain, known_career_url


def _dedupe_companies(
    records: list[tuple[str, str, str | None]],
) -> list[tuple[str, str, str | None]]:
    unique: dict[str, tuple[str, str, str | None]] = {}
    for name, domain, career_url in records:
        key = domain.lower()
        previous = unique.get(key)
        if previous is None or (career_url and not previous[2]):
            unique[key] = (name, key, career_url or (previous[2] if previous else None))
    return list(unique.values())


async def _fetch_yc(client: httpx.AsyncClient, limit: int) -> list[tuple[str, str, str | None]]:
    response = await client.get("https://yc-oss.github.io/api/companies/hiring.json")
    response.raise_for_status()
    payload = response.json()
    rows = payload if isinstance(payload, list) else payload.get("companies", []) if isinstance(payload, dict) else []
    records = []
    for company in rows:
        if not isinstance(company, dict):
            continue
        tags = company.get("tags") or []
        industries = company.get("industries") or []
        text = " ".join(
            str(value)
            for value in (
                tags if isinstance(tags, list) else [tags]
            ) + (
                industries if isinstance(industries, list) else [industries]
            ) + [
                company.get("one_liner") or "",
                company.get("long_description") or "",
            ]
        )
        if not _has_term(text, _COMPANY_TERMS):
            continue
        record = _company_record(
            company.get("name") or company.get("company_name"),
            company.get("website") or company.get("url"),
            company.get("career_url") or company.get("careers_url"),
        )
        if record:
            records.append(record)
            if len(records) >= limit:
                break
    return _dedupe_companies(records)


def _plain_comment(value: Any) -> str:
    parser = _CommentTextParser()
    parser.feed(str(value or ""))
    return " ".join(" ".join(parser.parts).split())


def _comment_company_name(text: str, domain: str) -> str:
    first_line = next((line.strip() for line in text.splitlines() if line.strip()), text.strip())
    first_line = re.sub(r"^\s*(?:[-*•]|\d+[.)])\s*", "", first_line)
    name = re.split(r"\s+(?:\||–|—)\s+|\s+-\s+", first_line, maxsplit=1)[0].strip(" :|,-")
    if not name or len(name) > 100:
        name = domain.split(".")[0].replace("-", " ").title()
    return name or domain


async def _fetch_hn(client: httpx.AsyncClient, limit: int) -> list[tuple[str, str, str | None]]:
    response = await client.get(
        "https://hn.algolia.com/api/v1/search_by_date",
        params={
            "query": "Ask HN Who is hiring",
            "tags": "story",
            "hitsPerPage": 2,
        },
    )
    response.raise_for_status()
    stories = response.json().get("hits") or []
    if not stories:
        return []
    story_id = stories[0].get("objectID")
    if not story_id:
        return []

    response = await client.get(
        "https://hn.algolia.com/api/v1/search",
        params={"tags": f"comment,story_{story_id}", "hitsPerPage": 200},
    )
    response.raise_for_status()
    records = []
    for comment in response.json().get("hits") or []:
        text = _plain_comment(comment.get("comment_text"))
        if not _has_term(text, _JOB_TERMS):
            continue
        raw_text = str(comment.get("comment_text") or "")
        urls = [
            match.group(0).rstrip(".,;:!?)]}")
            for match in _RAW_URL_PATTERN.finditer(raw_text)
        ]
        for url in dict.fromkeys(urls):
            record = _company_record(None, url, url if _has_term(url.lower(), CAREER_LINK_TERMS) else None)
            if record:
                _, domain, career_url = record
                records.append((_comment_company_name(text, domain), domain, career_url))
                if len(records) >= limit:
                    return _dedupe_companies(records)
    return _dedupe_companies(records)


def _cdx_originals(response_text: str) -> list[str]:
    try:
        payload = json.loads(response_text)
    except json.JSONDecodeError:
        payload = None
    if isinstance(payload, list):
        rows = payload
        if rows and rows[0] in (["original"], "original"):
            rows = rows[1:]
        return [
            str(row[0] if isinstance(row, list) and row else row).strip()
            for row in rows
            if isinstance(row, (str, list)) and row
        ]
    originals = []
    for line in response_text.splitlines():
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            row = line
        if isinstance(row, list):
            row = row[0] if row else ""
        if isinstance(row, str) and row.strip().lower() != "original":
            originals.append(row.strip())
    return originals


async def _fetch_dotai(client: httpx.AsyncClient, limit: int) -> list[tuple[str, str, str | None]]:
    records = []
    for path_filter in ("careers", "jobs"):
        response = await _get_wayback_cdx_response(
            client,
            {
                "url": "*.ai",
                "matchType": "domain",
                "output": "json",
                "fl": "original",
                "collapse": "urlkey",
                "limit": limit,
                "filter": f"original:.*{path_filter}.*",
            },
        )
        if response is None:
            return _dedupe_companies(records)
        for candidate in _cdx_originals(response.text):
            if not candidate:
                continue
            url = candidate if re.match(r"^https?://", candidate, re.I) else f"https://{candidate}"
            record = _company_record(None, url, url)
            if record and record[1].endswith(".ai"):
                records.append(record)
                if len(records) >= limit:
                    return _dedupe_companies(records)
    return _dedupe_companies(records)


async def _get_wayback_cdx_response(
    client: httpx.AsyncClient, params: dict[str, str | int]
) -> httpx.Response | None:
    retry_statuses = {403, 429, 502, 503, 504}
    for attempt in range(3):
        try:
            response = await client.get(
                WAYBACK_CDX_URL,
                params=params,
                headers=WAYBACK_HEADERS,
            )
        except httpx.TimeoutException:
            if attempt < 2:
                await asyncio.sleep(2**attempt)
                continue
            _logger.warning(
                "Internet Archive CDX request timed out after retries; "
                "skipping dotai discovery"
            )
            return None
        if response.status_code not in retry_statuses:
            response.raise_for_status()
            return response
        if attempt < 2:
            await asyncio.sleep(2**attempt)
    _logger.warning(
        "Internet Archive CDX request returned HTTP %s after retries; "
        "skipping dotai discovery",
        response.status_code,
    )
    return None


def _existing_domains() -> set[str]:
    with sqlite3.connect(DB_PATH) as conn:
        return {
            str(row[0]).lower()
            for row in conn.execute("SELECT LOWER(token) FROM companies WHERE ats = 'direct'")
        }


def _supported_ats_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(_host_is_domain(host, domain) for domain in SUPPORTED_ATS_DOMAINS)


def _is_aggregator_domain(host: str) -> bool:
    return any(
        _host_is_domain(host, domain)
        for domain in (*SUPPORTED_ATS_DOMAINS, *SOCIAL_DOMAINS, *AGGREGATOR_DOMAINS)
    )


def _company_domain_from_url(value: Any) -> str | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    url = raw if re.match(r"^https?://", raw, re.I) else f"https://{raw}"
    try:
        if not _safe_url(url):
            return None
        host = (urlparse(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return None
    if host.startswith("www."):
        host = host[4:]
    return None if _is_aggregator_domain(host) else host


def _company_words(value: Any) -> list[str]:
    words = re.findall(r"[a-z0-9]+", str(value or "").casefold())
    while words and words[-1] in LEGAL_SUFFIXES:
        words.pop()
    words = [word for word in words if word not in {"the", "company", "group"}]
    if len(words) > 1:
        words = [word for word in words if word != "ai"]
    return words


def _strong_company_name_overlap(company_name: str, candidate_name: str) -> bool:
    company_words = set(_company_words(company_name))
    candidate_words = set(_company_words(candidate_name))
    if not company_words or not candidate_words:
        return False
    shared = company_words & candidate_words
    return (
        bool(shared)
        and len(shared) / len(company_words) >= 0.6
        and len(shared) / len(candidate_words) >= 0.5
    )


def _page_title(page_text: str) -> str:
    parser = _PageParser()
    parser.feed(page_text)
    return " ".join(" ".join(parser.title_parts).split())


async def _company_domain_from_ats_board(
    client: httpx.AsyncClient,
    company_name: str,
    board_url: str,
) -> str | None:
    page = await _fetch_page(client, board_url, allow_ats=True)
    if not page:
        return None
    parser = _PageParser()
    parser.feed(page[0].text)
    for href, anchor_text in parser.anchors:
        candidate_url = urljoin(page[1], href)
        domain = _company_domain_from_url(candidate_url)
        if not domain:
            continue
        host_name = domain.split(".", 1)[0].replace("-", " ")
        label = f"{anchor_text} {host_name}"
        if (
            re.search(r"\b(?:official|company|website|homepage|about)\b", anchor_text, re.I)
            or _strong_company_name_overlap(company_name, label)
        ):
            return domain
    return None


_LOOKUP_NOT_PROVIDED = object()


async def _find_company_with_ats_scrapers(name: str) -> Any:
    if _ats_scrapers_find_company is None or not name.strip():
        return None
    try:
        result = await asyncio.wait_for(
            asyncio.to_thread(_ats_scrapers_find_company, name.strip()),
            timeout=10.0,
        )
        if inspect.isawaitable(result):
            result = await asyncio.wait_for(result, timeout=10.0)
        return result
    except Exception as exc:
        _logger.warning("ats_scrapers.find_company failed for %s: %s", name, exc)
        return None


def _company_lookup_fields(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        return {"url": value}
    if isinstance(value, (list, tuple)):
        for item in value:
            fields = _company_lookup_fields(item)
            if fields:
                return fields
    if hasattr(value, "__dict__"):
        return vars(value)
    return {}


def _company_lookup_career_url(value: Any) -> str:
    fields = _company_lookup_fields(value)
    for key in ("career_url", "careers_url", "jobs_url", "career_page", "job_board"):
        raw_url = str(fields.get(key) or "").strip()
        if raw_url:
            candidate = raw_url if raw_url.startswith(("http://", "https://")) else f"https://{raw_url}"
            if _safe_url(candidate, allow_ats=True):
                return candidate
    return ""


def _company_lookup_ats(value: Any) -> str:
    fields = _company_lookup_fields(value)
    raw_ats = next(
        (
            fields.get(key)
            for key in ("detected_ats", "ats", "ats_name", "provider", "platform")
            if fields.get(key)
        ),
        "",
    )
    return re.sub(r"[^a-z0-9_-]+", "", str(raw_ats).strip().lower())


async def _resolve_company_domain(
    client: httpx.AsyncClient,
    name: str,
    token: str,
    board_url: str,
    ats_scrapers_result: Any = _LOOKUP_NOT_PROVIDED,
) -> str | None:
    if ats_scrapers_result is _LOOKUP_NOT_PROVIDED:
        ats_scrapers_result = await _find_company_with_ats_scrapers(name or token)
    lookup_fields = _company_lookup_fields(ats_scrapers_result)
    for key in ("company_website", "website", "company_url", "domain", "url"):
        domain = _company_domain_from_url(lookup_fields.get(key))
        if domain:
            return domain

    domain = _company_domain_from_url(board_url)
    if domain:
        return domain

    company_name = name.strip() or token.strip()
    if board_url and _supported_ats_url(board_url):
        domain = await _company_domain_from_ats_board(
            client,
            company_name,
            board_url,
        )
        if domain:
            return domain

    if company_name:
        try:
            clean_name = " ".join(_company_words(company_name)) or company_name
            response = await client.get(
                CLEARBIT_URL,
                params={"query": clean_name},
                timeout=6.0,
            )
            response.raise_for_status()
            suggestions = response.json()
            if isinstance(suggestions, list):
                for suggestion in suggestions:
                    if not isinstance(suggestion, dict):
                        continue
                    if not _strong_company_name_overlap(
                        company_name,
                        str(suggestion.get("name") or ""),
                    ):
                        continue
                    domain = _company_domain_from_url(suggestion.get("domain"))
                    if domain:
                        return domain
        except (httpx.HTTPError, ValueError) as exc:
            _logger.debug("Clearbit company lookup failed for %s: %s", company_name, exc)

    fallback_name = name.strip()
    words = _company_words(fallback_name)
    if not words:
        fallback_name = token.strip()
        if "." in fallback_name:
            fallback_name = fallback_name.split(".", 1)[0]
        words = _company_words(fallback_name)
    if not words:
        return None
    slug = re.sub(r"[^a-z0-9]", "", "".join(words))[:63]
    main_word = words[0]
    if not slug or not main_word:
        return None
    for suffix in (".com", ".ai", ".io", ".in", ".co"):
        candidate = f"{slug}{suffix}"
        try:
            response = await client.get(
                f"https://{candidate}",
                timeout=5.0,
                follow_redirects=False,
            )
        except httpx.HTTPError:
            continue
        title = _page_title(response.text) if response.status_code == 200 else ""
        if response.status_code == 200 and _strong_company_name_overlap(company_name, title):
            final_domain = _company_domain_from_url(str(response.url or candidate))
            if final_domain:
                return final_domain
    return None


async def _fetch_page(
    client: httpx.AsyncClient,
    url: str,
    *,
    allow_ats: bool = False,
    timeout: float = 20.0,
) -> tuple[httpx.Response, str] | None:
    current_url = url
    for _ in range(6):
        if not _safe_url(current_url, allow_ats=allow_ats):
            return None
        try:
            response = await client.get(
                current_url,
                timeout=timeout,
                follow_redirects=False,
            )
        except httpx.HTTPError:
            return None
        if response.status_code in (301, 302, 303, 307, 308):
            redirect = response.headers.get("location")
            if not redirect:
                return None
            current_url = urljoin(current_url, redirect)
            continue
        if response.status_code != 200:
            return None
        final_url = str(response.url or current_url)
        if not _safe_url(final_url, allow_ats=allow_ats):
            return None
        return response, final_url
    return None


async def _find_career_page_impl(
    client: httpx.AsyncClient,
    domain: str,
    known_url: str | None,
    homepage_fallback: bool = False,
) -> tuple[str, str, bool] | None:
    if known_url:
        page = await _fetch_page(client, known_url, allow_ats=_supported_ats_url(known_url))
        if page:
            return page[1], page[0].text, True

    homepage = await _fetch_page(client, f"https://{domain}")
    if not homepage:
        homepage = await _fetch_page(client, f"http://{domain}")
    if homepage:
        parser = _PageParser()
        parser.feed(homepage[0].text)
        candidates = []
        for href, _ in parser.anchors:
            if not href or href.startswith(("#", "mailto:", "javascript:")):
                continue
            if any(term in href.lower() for term in CAREER_LINK_TERMS):
                candidate = urljoin(homepage[1], href)
                if not _is_non_career_url(candidate) and candidate not in candidates:
                    candidates.append(candidate)
        for candidate in candidates:
            page = await _fetch_page(
                client,
                candidate,
                allow_ats=_supported_ats_url(candidate),
            )
            if page:
                return page[1], page[0].text, True

    probes = [f"https://{domain}{path}" for path in CAREER_PATHS]
    probes.extend((f"https://careers.{domain}", f"https://jobs.{domain}"))
    for candidate in probes:
        page = await _fetch_page(client, candidate, allow_ats=_supported_ats_url(candidate))
        if page:
            return page[1], page[0].text, True
    if homepage_fallback and homepage:
        homepage_path = (urlparse(homepage[1]).path or "").lower()
        homepage_parser = _PageParser()
        homepage_parser.feed(homepage[0].text)
        has_ats_jobs = any(
            _ats_board_descriptor(urljoin(homepage[1], embedded_url))
            for embedded_url in [
                *homepage_parser.embedded_urls,
                *(href for href, _ in homepage_parser.anchors),
            ]
        )
        is_career_page = any(term in homepage_path for term in CAREER_LINK_TERMS) or has_ats_jobs
        return homepage[1], homepage[0].text, is_career_page
    return None


def _career_page_classification(
    career_url: str,
    page_text: str,
    ats_scrapers_result: Any = None,
) -> tuple[str, str]:
    parser = _PageParser()
    parser.feed(page_text)
    board_urls = [
        career_url,
        *parser.embedded_urls,
        *(href for href, _ in parser.anchors),
    ]
    descriptors = [
        descriptor
        for raw_url in board_urls
        if (descriptor := _ats_board_descriptor(urljoin(career_url, raw_url)))
    ]
    api_descriptor = next(
        (descriptor for descriptor in descriptors if descriptor[0] in ATS_API_PROVIDERS),
        None,
    )
    detected_ats = (
        api_descriptor[0]
        if api_descriptor
        else descriptors[0][0]
        if descriptors
        else _company_lookup_ats(ats_scrapers_result)
    )
    if api_descriptor:
        return "ats_api", detected_ats

    has_job_postings = False
    for script in parser.jsonld:
        try:
            has_job_postings = has_job_postings or any(
                _jsonld_objects(json.loads(script))
            )
        except json.JSONDecodeError:
            continue
    if not has_job_postings:
        for script in parser.next_data:
            try:
                if any(_next_data_job_objects(json.loads(script))):
                    has_job_postings = True
                    break
            except json.JSONDecodeError:
                continue
    if has_job_postings:
        return "json_ld", detected_ats

    if (
        bool(ats_scrapers_result)
        and _ats_scrapers_search is not None
        and detected_ats
    ):
        return "ats_scrapers", detected_ats
    if parser.embedded_urls and not parser.anchors:
        return "js_only", detected_ats
    return "custom_html", detected_ats


async def _discover_company_career_page(
    client: httpx.AsyncClient,
    company: sqlite3.Row,
    *,
    use_browser: bool = False,
) -> dict[str, str]:
    name = str(company["name"] or company["token"] or "")
    lookup = await _find_company_with_ats_scrapers(name)
    domain = await _resolve_company_domain(
        client,
        name,
        str(company["token"] or ""),
        str(company["board_url"] or ""),
        lookup,
    )
    candidate_url = _company_lookup_career_url(lookup)
    board_url = str(company["board_url"] or "")
    if not candidate_url and _supported_ats_url(board_url):
        candidate_url = board_url

    found: tuple[str, str, bool] | None = None
    if candidate_url:
        page = await _fetch_page(
            client,
            candidate_url,
            allow_ats=_supported_ats_url(candidate_url),
            timeout=10.0,
        )
        if page:
            found = (page[1], page[0].text, True)
    if not found and domain:
        found = await _find_career_page_impl(
            client,
            domain,
            None,
            homepage_fallback=True,
        )
    if found:
        career_url, page_text, _ = found
        career_type, detected_ats = _career_page_classification(
            career_url,
            page_text,
            lookup,
        )
        if use_browser and career_type == "js_only":
            rendered = await _render_page_with_playwright(career_url)
            if rendered:
                rendered_type, rendered_ats = _career_page_classification(
                    career_url,
                    rendered,
                    lookup,
                )
                if rendered_type in {"ats_api", "ats_scrapers", "json_ld"}:
                    career_type = rendered_type
                    detected_ats = rendered_ats or detected_ats
        return {
            "career_url": career_url,
            "career_type": career_type,
            "detected_ats": detected_ats,
        }

    if lookup and _ats_scrapers_search is not None and _company_lookup_ats(lookup):
        return {
            "career_url": candidate_url,
            "career_type": "ats_scrapers",
            "detected_ats": _company_lookup_ats(lookup),
        }
    return {
        "career_url": candidate_url,
        "career_type": "not_found",
        "detected_ats": _company_lookup_ats(lookup),
    }


async def _find_career_page(
    client: httpx.AsyncClient,
    domain: str,
    known_url: str | None,
    semaphore: asyncio.Semaphore,
) -> tuple[str, str] | None:
    async with semaphore:
        result = await _find_career_page_impl(client, domain, known_url)
    return result[:2] if result else None


def _jsonld_objects(value: Any):
    if isinstance(value, list):
        for item in value:
            yield from _jsonld_objects(item)
    elif isinstance(value, dict):
        raw_type = value.get("@type") or []
        types = raw_type if isinstance(raw_type, list) else [raw_type]
        if any(str(item).rsplit("/", 1)[-1].rsplit("#", 1)[-1].lower() == "jobposting" for item in types):
            yield value
        for child in value.values():
            if isinstance(child, (dict, list)):
                yield from _jsonld_objects(child)


def _location_text(value: Any) -> str:
    if isinstance(value, list):
        parts = [_location_text(item) for item in value]
        return _clean_location_candidate(", ".join(part for part in parts if part))
    if isinstance(value, str):
        return _clean_location_candidate(value)
    if not isinstance(value, dict):
        return ""
    address = value.get("address")
    if isinstance(address, dict):
        parts = []
        for key in ("streetAddress", "addressLocality", "addressRegion", "addressCountry"):
            item = address.get(key)
            if isinstance(item, dict):
                item = item.get("name") or item.get("addressCountry")
            if item:
                parts.append(str(item).strip())
        if parts:
            return _clean_location_candidate(", ".join(parts))
    name = value.get("name") or value.get("locationName") or value.get("displayName")
    if name:
        return _clean_location_candidate(str(name))
    parts = [
        str(value[key]).strip()
        for key in ("city", "locality", "region", "state", "country")
        if value.get(key)
    ]
    return _clean_location_candidate(", ".join(dict.fromkeys(parts)))


def _clean_location_candidate(value: str) -> str:
    text = " ".join(value.split()).strip(" ,.-")
    if (
        not text
        or text.casefold() in {"unknown", "n/a", "not specified", "not available"}
        or _LOCATION_PROSE_PREFIX_RE.match(text)
    ):
        return ""
    if (
        len(text) > 70
        and not re.search(r"\b(?:remote|telecommute|work from anywhere)\b", text, re.I)
        and not _KNOWN_LOCATION_RE.search(text)
    ):
        return ""
    return text


def _normalize_title_location(title: Any, location: Any) -> tuple[str, str]:
    title_input = html.unescape(re.sub(r"<[^>]*>", " ", str(title or "")))
    title_input = " ".join(title_input.split())
    location_text = _location_text(location)
    if not location_text:
        title_text, location_text = _split_trailing_title_location(title_input)
        if location_text:
            return title_text, location_text
    return _normalize_job_title(title_input), location_text


def _is_remote_value(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return bool(re.search(r"\b(?:remote|telecommute|true|yes)\b", str(value or ""), re.I))


def _next_data_job_objects(value: Any):
    if isinstance(value, list):
        for item in value:
            yield from _next_data_job_objects(item)
    elif isinstance(value, dict):
        title = value.get("title") or value.get("name")
        url_value = next(
            (
                value.get(key)
                for key in ("url", "jobUrl", "absolute_url", "applyUrl", "slug")
                if value.get(key)
            ),
            None,
        )
        has_location = any(
            key in value
            for key in ("location", "jobLocation", "locations", "locationName", "city")
        )
        if isinstance(title, str) and url_value and has_location:
            yield value
        for child in value.values():
            if isinstance(child, (dict, list)):
                yield from _next_data_job_objects(child)


def _job_url(value: Any, base_url: str) -> str:
    raw_url = str(value or "").strip()
    if not raw_url:
        return ""
    if not re.match(r"^https?://", raw_url, re.I) and "/" not in raw_url:
        raw_url = f"jobs/{raw_url}"
    return urljoin(base_url, raw_url)


def _direct_job(
    domain: str,
    title: str,
    description: str,
    location: str,
    url: str,
    updated_at: Any,
    *,
    experience: Any = "",
    experience_min: Any = None,
    experience_max: Any = None,
) -> dict[str, Any]:
    title, location = _normalize_title_location(title, location)
    digest = hashlib.sha256(f"{url}|{title}".encode("utf-8")).hexdigest()[:16]
    exp_min, exp_max, exp_label = _experience_fields({
        "title": title,
        "description": f"{description} {experience}",
        "experience_min": experience_min,
        "experience_max": experience_max,
    })
    return {
        "id": f"direct_{domain}_{digest}",
        "title": title,
        "location": location or "Unknown",
        "absolute_url": url,
        "updated_at": str(updated_at or ""),
        "description": description,
        "exp_min": exp_min,
        "exp_max": exp_max,
        "exp_label": exp_label,
    }


def _extract_direct_jobs(
    domain: str,
    career_url: str,
    page_text: str,
    *,
    allow_ats_urls: bool = False,
    include_anchors: bool = True,
) -> list[dict[str, Any]]:
    parser = _PageParser()
    parser.feed(page_text)
    jobs = []
    seen: set[str] = set()

    def add_job(
        title: Any,
        description: Any,
        location: str,
        url: Any,
        updated_at: Any,
        *,
        experience: Any = "",
        experience_min: Any = None,
        experience_max: Any = None,
        require_ai: bool = True,
    ) -> None:
        title_text, location_text = _normalize_title_location(title, location)
        description_text = _page_visible_text(str(description or ""))
        if not _valid_job_title(title_text) or (
            require_ai and not _job_matches_ai(title_text, description_text, url)
        ):
            return
        job_url = _job_url(url, career_url)
        if not _is_job_detail_url(job_url, allow_ats=allow_ats_urls):
            return
        job = _direct_job(
            domain,
            title_text,
            description_text,
            location_text,
            job_url,
            updated_at,
            experience=experience,
            experience_min=experience_min,
            experience_max=experience_max,
        )
        if job["id"] not in seen:
            seen.add(job["id"])
            jobs.append(job)

    for script in parser.jsonld:
        try:
            payload = json.loads(script)
        except json.JSONDecodeError:
            continue
        for posting in _jsonld_objects(payload):
            title = posting.get("title") or posting.get("name")
            experience = posting.get("experienceRequirements") or ""
            description = f"{posting.get('description') or ''} {experience}"
            location = _location_text(
                posting.get("jobLocation")
                or posting.get("applicantLocationRequirements")
            )
            remote_value = posting.get("jobLocationType") or ""
            remote_types = remote_value if isinstance(remote_value, list) else [remote_value]
            remote = any("telecommute" in str(item).lower() for item in remote_types)
            if remote and not location.lower().endswith("(remote)"):
                location = f"{location} (Remote)" if location else "Remote"
            posting_url = posting.get("url")
            if not posting_url:
                page_ref = posting.get("mainEntityOfPage")
                posting_url = page_ref.get("@id") if isinstance(page_ref, dict) else page_ref
            if not posting_url:
                posting_url = posting.get("@id")
            add_job(
                title,
                description,
                location,
                posting_url,
                posting.get("datePosted"),
                experience=experience,
            )

    for script in parser.next_data:
        try:
            payload = json.loads(script)
        except json.JSONDecodeError:
            continue
        for posting in _next_data_job_objects(payload):
            title = posting.get("title") or posting.get("name")
            location = _location_text(
                posting.get("location")
                or posting.get("jobLocation")
                or posting.get("locations")
            )
            remote = _is_remote_value(posting.get("isRemote")) or _is_remote_value(
                posting.get("remote")
            )
            if remote and "remote" not in location.lower():
                location = f"{location} (Remote)" if location else "Remote"
            add_job(
                title,
                posting.get("description") or posting.get("summary") or "",
                location,
                posting.get("url")
                or posting.get("jobUrl")
                or posting.get("absolute_url")
                or posting.get("applyUrl")
                or posting.get("slug"),
                posting.get("updatedAt") or posting.get("datePosted"),
                experience=posting.get("experience") or posting.get("experienceRequirements") or "",
                experience_min=(
                    posting.get("experience_min")
                    if posting.get("experience_min") is not None
                    else posting.get("exp_min")
                ),
                experience_max=(
                    posting.get("experience_max")
                    if posting.get("experience_max") is not None
                    else posting.get("exp_max")
                ),
            )

    if include_anchors:
        for href, anchor_text in parser.anchors:
            title = _normalize_job_title(anchor_text)
            normalized = title.lower().strip(" .:-")
            if not title or normalized in {"all jobs", "careers", "jobs", "view all jobs", "view careers"}:
                continue
            add_job(title, "", "", href, "", require_ai=True)
    return jobs


async def _extract_embedded_ats_jobs(
    client: httpx.AsyncClient,
    domain: str,
    career_url: str,
    page_text: str,
    *,
    include_unstructured: bool = True,
) -> list[dict[str, Any]]:
    parser = _PageParser()
    parser.feed(page_text)
    board_urls: list[tuple[str, str, str]] = []
    seen_boards: set[tuple[str, str]] = set()
    embedded_urls = [
        career_url,
        *parser.embedded_urls,
        *(href for href, _ in parser.anchors),
    ]
    for raw_url in embedded_urls:
        descriptor = _ats_board_descriptor(urljoin(career_url, raw_url))
        if descriptor and descriptor[:2] not in seen_boards:
            seen_boards.add(descriptor[:2])
            board_urls.append(descriptor)
    jobs = []
    for provider, slug, board_url in board_urls[:8]:
        if provider == "workday":
            jobs.extend(
                await _extract_workday_api_jobs(client, domain, slug, board_url)
            )
            continue
        for feed_url in _ats_feed_urls(provider, slug, board_url):
            try:
                response = await client.get(feed_url, timeout=10.0)
                if response.status_code != 200:
                    continue
                try:
                    payload = response.json()
                except ValueError:
                    if include_unstructured:
                        jobs.extend(
                            _extract_direct_jobs(
                                domain,
                                feed_url,
                                response.text,
                                allow_ats_urls=True,
                            )
                        )
                    continue
            except (httpx.HTTPError, ValueError):
                continue
            provider_jobs = _extract_ats_payload_jobs(
                domain,
                provider,
                board_url,
                payload,
            )
            jobs.extend(provider_jobs)
            if provider_jobs:
                break

        if include_unstructured:
            page = await _fetch_page(client, board_url, allow_ats=True, timeout=8.0)
            if page:
                jobs.extend(
                    _extract_direct_jobs(
                        domain,
                        page[1],
                        page[0].text,
                        allow_ats_urls=True,
                    )
                )
    unique_jobs = []
    seen_jobs: set[str] = set()
    for job in jobs:
        if job["id"] not in seen_jobs:
            seen_jobs.add(job["id"])
            unique_jobs.append(job)
    return unique_jobs


def _ats_feed_urls(provider: str, slug: str, board_url: str) -> tuple[str, ...]:
    encoded_slug = quote(slug.strip("/"), safe="-._~")
    feeds = {
        "greenhouse": (
            f"https://boards-api.greenhouse.io/v1/boards/{encoded_slug}/jobs?content=true",
        ),
        "ashby": (
            f"https://api.ashbyhq.com/posting-api/job-board/{encoded_slug}?includeCompensation=true",
        ),
        "lever": (f"https://api.lever.co/v0/postings/{encoded_slug}?mode=json",),
        "workable": (
            f"https://apply.workable.com/api/v1/widget/accounts/{encoded_slug}/?details=true",
        ),
        "pinpoint": (f"{board_url}/postings.json", f"{board_url}/api/v1/jobs"),
        "breezy": (f"{board_url}/json",),
        "bamboohr": (f"{board_url}/careers/list",),
        "teamtailor": (f"{board_url}/jobs.json", f"{board_url}/jobs"),
        "smartrecruiters": (
            f"https://api.smartrecruiters.com/v1/companies/{encoded_slug}/postings",
        ),
    }
    return feeds.get(provider, ())


async def _extract_workday_api_jobs(
    client: httpx.AsyncClient,
    domain: str,
    tenant: str,
    board_url: str,
) -> list[dict[str, Any]]:
    parsed = urlparse(board_url)
    host = parsed.hostname or ""
    site = next((part for part in parsed.path.split("/") if part), "External")
    endpoint = (
        f"https://{host}/wday/cxs/{quote(tenant, safe='-._~')}/"
        f"{quote(site, safe='-._~')}/jobs"
    )
    jobs = []
    for offset in range(0, 1000, 100):
        try:
            response = await client.post(
                endpoint,
                json={
                    "appliedFacets": {},
                    "limit": 100,
                    "offset": offset,
                    "searchText": "",
                },
                timeout=10.0,
            )
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError):
            break
        page_jobs = _extract_ats_payload_jobs(
            domain,
            "workday",
            board_url,
            payload,
        )
        jobs.extend(page_jobs)
        postings = payload.get("jobPostings") if isinstance(payload, dict) else None
        if not isinstance(postings, list) or len(postings) < 100:
            break
    return jobs


def _nested_job_records(value: Any):
    if isinstance(value, list):
        for item in value:
            yield from _nested_job_records(item)
    elif isinstance(value, dict):
        title = next(
            (
                value.get(key)
                for key in (
                    "title", "text", "job_title", "jobTitle",
                    "jobOpeningName", "positionTitle", "name",
                )
                if value.get(key)
            ),
            None,
        )
        if isinstance(title, str):
            yield value
        for child in value.values():
            if isinstance(child, (dict, list)):
                yield from _nested_job_records(child)


def _ats_payload_job(
    domain: str,
    provider: str,
    board_url: str,
    record: dict[str, Any],
) -> dict[str, Any] | None:
    categories = record.get("categories")
    categories = categories if isinstance(categories, dict) else {}
    title = next(
        (
            record.get(key)
            for key in (
                "title", "text", "job_title", "jobTitle",
                "jobOpeningName", "positionTitle", "name",
            )
            if record.get(key)
        ),
        "",
    )
    identifier = (
        record.get("id")
        or record.get("shortcode")
        or record.get("shortCode")
        or record.get("slug")
        or record.get("jobPostingId")
        or record.get("jobReqId")
        or ""
    )
    url = next(
        (
            record.get(key)
            for key in (
                "absolute_url", "jobUrl", "job_url", "hostedUrl", "url",
                "applyUrl", "apply_url", "url_path", "externalPath",
                "external_path", "ref",
            )
            if record.get(key)
        ),
        "",
    )
    if not url and identifier:
        detail_paths = {
            "greenhouse": f"/jobs/{identifier}",
            "ashby": f"/{identifier}",
            "lever": f"/{identifier}",
            "workable": f"/j/{identifier}",
            "pinpoint": f"/postings/{identifier}",
            "breezy": f"/jobs/{identifier}",
            "bamboohr": f"/careers/{identifier}",
            "teamtailor": f"/jobs/{identifier}",
            "smartrecruiters": f"/{identifier}",
            "workday": f"/{identifier}",
        }
        url = urljoin(board_url, detail_paths.get(provider, f"/jobs/{identifier}"))

    location_value = (
        record.get("location")
        or record.get("locationName")
        or record.get("location_name")
        or record.get("locationsText")
        or record.get("locationText")
        or record.get("primaryLocation")
        or record.get("locations")
        or record.get("jobLocation")
        or categories.get("location")
        or record.get("workplace")
    )
    title, location = _normalize_title_location(title, location_value)
    workplace = " ".join(
        str(record.get(key) or "")
        for key in ("workplaceType", "locationType", "workplace_type", "remote")
    )
    remote = _is_remote_value(record.get("isRemote")) or _is_remote_value(
        record.get("is_remote")
    ) or bool(
        re.search(r"\b(?:remote|telecommute)\b", workplace, re.I)
    )
    if remote and "remote" not in location.lower():
        location = f"{location} (Remote)" if location else "Remote"

    description = " ".join(
        str(record.get(key) or "")
        for key in (
            "description", "descriptionHtml", "content", "details",
            "jobDescription", "job_description", "description_html",
            "requirements", "experience", "experienceRequirements",
        )
    )
    description = _page_visible_text(description)
    job_url = _job_url(url, board_url)
    if (
        not _valid_job_title(title)
        or not _job_matches_ai(title, description, job_url)
        or not _is_job_detail_url(job_url, allow_ats=True)
    ):
        return None
    job = _direct_job(
        domain,
        _normalize_job_title(title),
        description,
        location,
        job_url,
        record.get("updated_at") or record.get("updatedAt") or record.get("publishedAt"),
        experience=record.get("experience") or record.get("experienceRequirements") or "",
        experience_min=(
            record.get("experience_min")
            if record.get("experience_min") is not None
            else record.get("exp_min")
        ),
        experience_max=(
            record.get("experience_max")
            if record.get("experience_max") is not None
            else record.get("exp_max")
        ),
    )
    descriptor = _ats_board_descriptor(board_url)
    job["_source_ats"] = provider
    job["_source_token"] = descriptor[1] if descriptor else ""
    job["_source_job_id"] = str(identifier or "")
    job["_source_board_url"] = board_url
    return job


def _extract_ats_payload_jobs(
    domain: str,
    provider: str,
    board_url: str,
    payload: Any,
) -> list[dict[str, Any]]:
    jobs = []
    seen: set[str] = set()
    for record in _nested_job_records(payload):
        job = _ats_payload_job(domain, provider, board_url, record)
        if job and job["id"] not in seen:
            seen.add(job["id"])
            jobs.append(job)
    return jobs


def _is_job_path(value: str) -> bool:
    return bool(re.search(r"/(?:career|careers|job|jobs|openings?)(?:/|$)", value, re.I))


def _sitemap_locations(xml_text: str) -> list[str]:
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    return [
        (element.text or "").strip()
        for element in root.iter()
        if element.tag.rsplit("}", 1)[-1].lower() == "loc" and element.text
    ]


async def _sitemap_job_urls(
    client: httpx.AsyncClient,
    domain: str,
) -> list[str]:
    sitemap_urls = [f"https://{domain}/sitemap.xml"]
    robots = await _fetch_page(client, f"https://{domain}/robots.txt", timeout=8.0)
    if robots:
        sitemap_urls.extend(
            line.split(":", 1)[1].strip()
            for line in robots[0].text.splitlines()
            if line.lower().startswith("sitemap:") and ":" in line
        )

    job_urls: list[str] = []
    seen_sitemaps: set[str] = set()
    for sitemap_url in sitemap_urls:
        if sitemap_url in seen_sitemaps:
            continue
        seen_sitemaps.add(sitemap_url)
        page = await _fetch_page(client, sitemap_url, timeout=8.0)
        if not page:
            continue
        locations = _sitemap_locations(page[0].text)
        if any(location.lower().endswith(".xml") for location in locations):
            for nested in locations[:5]:
                if nested in seen_sitemaps:
                    continue
                seen_sitemaps.add(nested)
                nested_page = await _fetch_page(client, nested, timeout=8.0)
                if nested_page:
                    locations.extend(_sitemap_locations(nested_page[0].text))
        for location in locations:
            path = urlparse(location).path
            if not _is_job_path(path):
                continue
            if location not in job_urls:
                job_urls.append(location)
    ai_paths = [url for url in job_urls if _matching_job(urlparse(url).path)]
    other_paths = [url for url in job_urls if url not in ai_paths]
    return (ai_paths + other_paths)[:100]


def _infer_location(page_text: str) -> str:
    visible = _page_visible_text(page_text)
    remote = bool(re.search(r"\b(?:remote|telecommute|work from anywhere)\b", visible, re.I))
    match = re.search(
        r"\b(?:location|based in|office location)\s*[:\-]\s*"
        r"([A-Z][A-Za-z0-9.' -]{2,45}?)"
        r"(?=\s+(?:full[- ]time|part[- ]time|hybrid|remote|apply|employment type)\b|[.;|]|$)",
        visible,
        re.I,
    )
    if match:
        location = _location_text(match.group(1))
        if not location:
            return "Remote" if remote else ""
        return f"{location} (Remote)" if remote else location
    return "Remote" if remote else ""


async def _extract_sitemap_jobs(
    client: httpx.AsyncClient,
    domain: str,
) -> list[dict[str, Any]]:
    urls = await _sitemap_job_urls(client, domain)
    semaphore = asyncio.Semaphore(8)

    async def inspect(url: str) -> list[dict[str, Any]]:
        async with semaphore:
            page = await _fetch_page(client, url, allow_ats=_supported_ats_url(url), timeout=8.0)
        if not page:
            return []
        found = _extract_direct_jobs(domain, page[1], page[0].text, allow_ats_urls=True)
        parser = _PageParser()
        parser.feed(page[0].text)
        title, location = _normalize_title_location(
            parser.title_parts[0] if parser.title_parts else "",
            _infer_location(page[0].text),
        )
        description = _page_visible_text(page[0].text)
        if (
            _valid_job_title(title)
            and _job_matches_ai(title, description, page[1])
            and _is_job_detail_url(page[1], allow_ats=_supported_ats_url(page[1]))
        ):
            found.append(
                _direct_job(
                    domain,
                    title,
                    description,
                    location,
                    page[1],
                    "",
                )
            )
        return found

    candidates = urls[:12]
    results = await asyncio.gather(*(inspect(url) for url in candidates))
    unique: dict[str, dict[str, Any]] = {}
    for job in (item for group in results for item in group):
        unique.setdefault(job["id"], job)
    return list(unique.values())


async def _enrich_job_details(
    client: httpx.AsyncClient,
    domain: str,
    jobs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    missing = [
        job for job in jobs
        if str(job.get("location") or "").lower() in {"", "unknown"}
        or job.get("exp_label") == "Unspecified"
    ][:12]
    semaphore = asyncio.Semaphore(8)

    async def enrich(job: dict[str, Any]) -> dict[str, Any] | None:
        async with semaphore:
            page = await _fetch_page(
                client,
                str(job.get("absolute_url") or ""),
                allow_ats=True,
                timeout=8.0,
            )
        if not page:
            return job if _job_matches_ai(
                job.get("title"),
                job.get("description"),
                job.get("absolute_url"),
            ) else None
        detail_jobs = _extract_direct_jobs(
            domain,
            page[1],
            page[0].text,
            allow_ats_urls=True,
        )
        matched = next(
            (
                candidate for candidate in detail_jobs
                if candidate["absolute_url"].rstrip("/") == page[1].rstrip("/")
                or candidate["title"].casefold() == str(job.get("title") or "").casefold()
            ),
            None,
        )
        if matched:
            if str(job.get("location") or "").lower() in {"", "unknown"}:
                job["location"] = matched["location"]
            if len(matched["description"]) > len(str(job.get("description") or "")):
                job["description"] = matched["description"]
            if job.get("exp_label") == "Unspecified":
                job["exp_min"] = matched["exp_min"]
                job["exp_max"] = matched["exp_max"]
                job["exp_label"] = matched["exp_label"]
        else:
            description = _page_visible_text(page[0].text)
            if len(description) > len(str(job.get("description") or "")):
                job["description"] = description
            if str(job.get("location") or "").lower() in {"", "unknown"}:
                job["location"] = _infer_location(page[0].text) or "Unknown"
            exp_min, exp_max, exp_label = _experience_fields({
                "title": job.get("title"),
                "description": job.get("description"),
            })
            if job.get("exp_label") == "Unspecified" and exp_label != "Unspecified":
                job["exp_min"], job["exp_max"], job["exp_label"] = (
                    exp_min, exp_max, exp_label
                )
        return job if _job_matches_ai(
            job.get("title"),
            job.get("description"),
            job.get("absolute_url"),
        ) else None

    detailed = await asyncio.gather(*(enrich(job) for job in missing))
    detailed_by_id = {job["id"]: job for job in detailed if job}
    return [
        detailed_by_id.get(job["id"], job)
        for job in jobs
        if _job_matches_ai(
            job.get("title"),
            job.get("description"),
            job.get("absolute_url"),
        )
        and (job not in missing or job["id"] in detailed_by_id)
    ]


async def _extract_career_page_jobs(
    client: httpx.AsyncClient,
    domain: str,
    career_url: str,
    page_text: str,
    *,
    use_browser: bool = False,
) -> list[dict[str, Any]]:
    jobs = _extract_direct_jobs(
        domain,
        career_url,
        page_text,
        allow_ats_urls=True,
    )
    jobs.extend(
        await _extract_embedded_ats_jobs(
            client,
            domain,
            career_url,
            page_text,
        )
    )
    sitemap_scanned = False
    if not jobs:
        jobs.extend(await _extract_sitemap_jobs(client, domain))
        sitemap_scanned = True
    if jobs and not sitemap_scanned:
        jobs = await _enrich_job_details(client, domain, jobs)
    if not jobs and use_browser and async_playwright is not None:
        rendered = await _render_page_with_playwright(career_url)
        if rendered:
            jobs = _extract_direct_jobs(
                domain,
                career_url,
                rendered,
                allow_ats_urls=True,
            )
            jobs.extend(await _extract_embedded_ats_jobs(
                    client,
                    domain,
                    career_url,
                    rendered,
                ))
            if jobs:
                jobs = await _enrich_job_details(client, domain, jobs)
    jobs = [
        job for job in jobs
        if _job_matches_ai(
            job.get("title"),
            job.get("description"),
            job.get("absolute_url"),
        )
    ]
    unique_jobs = []
    seen_jobs: set[str] = set()
    for job in jobs:
        if job["id"] not in seen_jobs:
            seen_jobs.add(job["id"])
            unique_jobs.append(job)
    return unique_jobs


async def _render_page_with_playwright(url: str) -> str:
    if async_playwright is None:
        return ""
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            try:
                page = await browser.new_page()
                await page.goto(url, wait_until="domcontentloaded", timeout=8000)
                return await page.content()
            finally:
                await browser.close()
    except (PlaywrightError, OSError, RuntimeError) as exc:
        _logger.warning("Playwright rendering failed for %s: %s", url, exc)
        return ""


def _quality_gate_job(job: dict[str, Any]) -> dict[str, Any] | None:
    cleaned = dict(job)
    title, location = _normalize_title_location(
        cleaned.get("title"),
        cleaned.get("location"),
    )
    absolute_url = str(
        cleaned.get("absolute_url") or cleaned.get("url") or ""
    ).strip()
    if not _valid_job_title(title) or not _is_job_detail_url(
        absolute_url,
        allow_ats=True,
    ):
        return None
    cleaned["title"] = title
    cleaned["location"] = _clean_location_candidate(location) or "Unknown"
    cleaned["absolute_url"] = absolute_url
    return cleaned


def _init_database() -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS companies (
                ats TEXT NOT NULL,
                token TEXT NOT NULL,
                name TEXT NOT NULL,
                board_url TEXT NOT NULL,
                job_count INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                career_url TEXT DEFAULT '',
                career_type TEXT DEFAULT '',
                detected_ats TEXT DEFAULT '',
                career_checked_at TEXT DEFAULT '',
                last_verified_at TEXT DEFAULT '',
                last_job_sync_at TEXT DEFAULT '',
                board_status TEXT DEFAULT 'active',
                consecutive_failures INTEGER DEFAULT 0,
                PRIMARY KEY (ats, token)
            );
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                ats TEXT NOT NULL,
                company_token TEXT NOT NULL,
                company_name TEXT NOT NULL,
                title TEXT NOT NULL,
                location TEXT NOT NULL,
                absolute_url TEXT NOT NULL,
                updated_at TEXT,
                description TEXT NOT NULL DEFAULT '',
                exp_min INTEGER,
                exp_max INTEGER,
                exp_label TEXT NOT NULL DEFAULT 'Unspecified',
                first_seen_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS direct_sync_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )
        columns = {row[1] for row in conn.execute("PRAGMA table_info(companies)")}
        company_migrations = {
            "career_url": "ALTER TABLE companies ADD COLUMN career_url TEXT DEFAULT ''",
            "career_type": "ALTER TABLE companies ADD COLUMN career_type TEXT DEFAULT ''",
            "detected_ats": "ALTER TABLE companies ADD COLUMN detected_ats TEXT DEFAULT ''",
            "career_checked_at": "ALTER TABLE companies ADD COLUMN career_checked_at TEXT DEFAULT ''",
            "last_verified_at": "ALTER TABLE companies ADD COLUMN last_verified_at TEXT DEFAULT ''",
            "last_job_sync_at": "ALTER TABLE companies ADD COLUMN last_job_sync_at TEXT DEFAULT ''",
            "board_status": "ALTER TABLE companies ADD COLUMN board_status TEXT DEFAULT 'active'",
            "consecutive_failures": "ALTER TABLE companies ADD COLUMN consecutive_failures INTEGER DEFAULT 0",
        }
        for column, statement in company_migrations.items():
            if column not in columns:
                try:
                    conn.execute(statement)
                except sqlite3.OperationalError:
                    if column not in {
                        row[1] for row in conn.execute("PRAGMA table_info(companies)")
                    }:
                        raise
        columns = {row[1] for row in conn.execute("PRAGMA table_info(jobs)")}
        migrations = {
            "description": "ALTER TABLE jobs ADD COLUMN description TEXT NOT NULL DEFAULT ''",
            "exp_min": "ALTER TABLE jobs ADD COLUMN exp_min INTEGER",
            "exp_max": "ALTER TABLE jobs ADD COLUMN exp_max INTEGER",
            "exp_label": "ALTER TABLE jobs ADD COLUMN exp_label TEXT NOT NULL DEFAULT 'Unspecified'",
            "applied_status": "ALTER TABLE jobs ADD COLUMN applied_status TEXT DEFAULT 'not_applied'",
            "first_seen_at": "ALTER TABLE jobs ADD COLUMN first_seen_at TEXT NOT NULL DEFAULT ''",
        }
        for column, statement in migrations.items():
            if column not in columns:
                conn.execute(statement)
        _seed_next_letter(conn)


def _initial_letter(conn: sqlite3.Connection) -> str:
    counts = {
        str(letter): (int(checked or 0), int(unchecked or 0))
        for letter, checked, unchecked in conn.execute(
            """
            SELECT
                CASE
                    WHEN UPPER(SUBSTR(TRIM(name), 1, 1)) BETWEEN 'A' AND 'Z'
                    THEN UPPER(SUBSTR(TRIM(name), 1, 1))
                    ELSE '0-9'
                END,
                SUM(CASE WHEN COALESCE(career_checked_at, '') <> '' THEN 1 ELSE 0 END),
                SUM(CASE WHEN COALESCE(career_checked_at, '') = '' THEN 1 ELSE 0 END)
            FROM companies
            GROUP BY 1
            """
        )
    }

    start_index = 1 if counts.get("A", (0, 0))[0] else 0
    for offset in range(len(LETTER_CYCLE)):
        letter = LETTER_CYCLE[(start_index + offset) % len(LETTER_CYCLE)]
        if counts.get(letter, (0, 0))[1]:
            return letter
    return "A"


def _seed_next_letter(conn: sqlite3.Connection) -> str:
    row = conn.execute(
        "SELECT value FROM direct_sync_state WHERE key = 'next_letter'"
    ).fetchone()
    if row and str(row[0]).strip().upper() in LETTER_CYCLE:
        return str(row[0]).strip().upper()

    letter = _initial_letter(conn)
    conn.execute(
        """
        INSERT INTO direct_sync_state (key, value)
        VALUES ('next_letter', ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (letter,),
    )
    return letter


def _get_next_letter(conn: sqlite3.Connection) -> str:
    return _seed_next_letter(conn)


def ensure_direct_cursor() -> str:
    _init_database()
    with sqlite3.connect(DB_PATH) as conn:
        return _get_next_letter(conn)


def _next_letter_after(current_letter: str) -> str:
    current = current_letter.strip().upper()
    if current not in LETTER_CYCLE:
        raise ValueError(f"Invalid letter cursor: {current_letter}")
    return LETTER_CYCLE[(LETTER_CYCLE.index(current) + 1) % len(LETTER_CYCLE)]


def _advance_letter(conn: sqlite3.Connection, current_letter: str) -> str:
    next_letter = _next_letter_after(current_letter)
    conn.execute(
        """
        INSERT INTO direct_sync_state (key, value)
        VALUES ('next_letter', ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (next_letter,),
    )
    conn.commit()
    return next_letter


def _letter_sql_clause(letter: str) -> tuple[str, tuple[str, ...]]:
    if letter not in LETTER_CYCLE:
        raise ValueError(f"Invalid letter: {letter}")
    if letter == "0-9":
        return "UPPER(SUBSTR(TRIM(name), 1, 1)) NOT BETWEEN 'A' AND 'Z'", ()
    return "UPPER(SUBSTR(TRIM(name), 1, 1)) = ?", (letter,)


def _validated_letter(letter: str) -> str:
    candidate = letter.strip().upper()
    if candidate == "AUTO":
        return "auto"
    if candidate not in LETTER_CYCLE:
        raise HTTPException(
            status_code=422,
            detail=f"letter must be 'auto', A-Z, or '0-9'; received {letter!r}",
        )
    return candidate


def _letter_counts(conn: sqlite3.Connection) -> dict[str, int]:
    counts = {letter: 0 for letter in LETTER_CYCLE}
    for initial, count in conn.execute(
        """
        SELECT UPPER(SUBSTR(TRIM(name), 1, 1)), COUNT(*)
        FROM companies
        GROUP BY UPPER(SUBSTR(TRIM(name), 1, 1))
        """
    ):
        letter = initial if initial in LETTER_CYCLE[:26] else "0-9"
        counts[letter] += count
    return counts


def _active_letter(conn: sqlite3.Connection, requested: str) -> str:
    validated = _validated_letter(requested)
    return _get_next_letter(conn) if validated == "auto" else validated


def cleanup_corrupt_direct_jobs(*, dry_run: bool = False) -> int:
    _init_database()
    conn = sqlite3.connect(DB_PATH)
    try:
        rows = conn.execute(
            "SELECT id, title, absolute_url FROM jobs WHERE LOWER(ats) = 'direct'"
        ).fetchall()
        invalid_ids = []
        title_updates = []
        for job_id, title, absolute_url in rows:
            if (
                not _valid_job_title(title)
                or not _is_job_detail_url(absolute_url, allow_ats=True)
            ):
                invalid_ids.append(job_id)
                continue
            normalized_title = _normalize_job_title(title)
            if normalized_title != title:
                title_updates.append((normalized_title, job_id))
        if invalid_ids and not dry_run:
            conn.executemany(
                "DELETE FROM jobs WHERE id = ? AND LOWER(ats) = 'direct'",
                [(job_id,) for job_id in invalid_ids],
            )
        if title_updates and not dry_run:
            conn.executemany(
                "UPDATE jobs SET title = ? WHERE id = ? AND LOWER(ats) = 'direct'",
                title_updates,
            )
        if (invalid_ids or title_updates) and not dry_run:
            conn.execute(
                """
                UPDATE companies
                SET job_count = (
                    SELECT COUNT(*)
                    FROM jobs
                    WHERE LOWER(jobs.ats) = 'direct'
                        AND jobs.company_token = companies.token
                )
                WHERE LOWER(ats) = 'direct'
                """
            )
        if not dry_run:
            conn.commit()
        return len(invalid_ids)
    finally:
        conn.close()


def _save_company_and_jobs(
    name: str,
    domain: str,
    career_url: str,
    jobs: list[dict[str, Any]],
) -> None:
    _init_database()
    jobs = [
        cleaned
        for job in jobs
        if (cleaned := _quality_gate_job(job)) is not None
    ]
    now = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO companies (ats, token, name, board_url, job_count, updated_at, career_url)
            VALUES ('direct', ?, ?, ?, ?, ?, ?)
            ON CONFLICT(ats, token) DO UPDATE SET
                name = excluded.name,
                board_url = excluded.board_url,
                job_count = excluded.job_count,
                updated_at = excluded.updated_at,
                career_url = excluded.career_url
            """,
            (domain, name, career_url, len(jobs), now, career_url),
        )
        existing_jobs = {
            row[0]: row
            for row in conn.execute(
                "SELECT id, applied_status, first_seen_at FROM jobs WHERE ats = 'direct' AND company_token = ?",
                (domain,),
            )
        }
        conn.execute(
            "DELETE FROM jobs WHERE ats = 'direct' AND company_token = ?",
            (domain,),
        )
        if jobs:
            conn.executemany(
                """
                INSERT INTO jobs (
                    id, ats, company_token, company_name, title, location,
                    absolute_url, updated_at, description, exp_min, exp_max, exp_label,
                    applied_status, first_seen_at
                )
                VALUES (?, 'direct', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, COALESCE(NULLIF(?, ''), datetime('now')))
                ON CONFLICT(id) DO UPDATE SET
                    company_token = excluded.company_token,
                    company_name = excluded.company_name,
                    title = excluded.title,
                    location = excluded.location,
                    absolute_url = excluded.absolute_url,
                    updated_at = excluded.updated_at,
                    description = excluded.description,
                    exp_min = excluded.exp_min,
                    exp_max = excluded.exp_max,
                    exp_label = excluded.exp_label,
                    first_seen_at = COALESCE(NULLIF(jobs.first_seen_at, ''), excluded.first_seen_at)
                WHERE jobs.ats = 'direct'
                """,
                [
                    (
                        job["id"], domain, name, job["title"], job["location"],
                        job["absolute_url"], job["updated_at"] or None,
                        job["description"], job["exp_min"], job["exp_max"],
                        job["exp_label"],
                        (existing_jobs.get(job["id"]) or (None, "not_applied", ""))[1] or "not_applied",
                        (existing_jobs.get(job["id"]) or (None, None, ""))[2] or "",
                    )
                    for job in jobs
                ],
            )


async def run_direct_sync(
    sources: str = DEFAULT_SOURCES,
    limit: int = 150,
    skip_existing: bool = True,
    use_browser: bool = False,
) -> None:
    if sync_state["running"] and sync_state["stage"] != "queued":
        return
    sync_state.update({
        "running": True,
        "stage": "discovering",
        "operation": "direct_sync",
        "stop_requested": False,
        "current_company": "",
        "domains_found": 0,
        "pages_found": 0,
        "jobs_saved": 0,
        "error": None,
    })
    errors = []
    try:
        _init_database()
        removed_jobs = cleanup_corrupt_direct_jobs()
        if removed_jobs:
            _logger.info("Removed %d invalid DIRECT jobs from the database", removed_jobs)
        selected_sources = [source.strip().lower() for source in sources.split(",") if source.strip()]
        records: list[tuple[str, str, str | None]] = []
        async with httpx.AsyncClient(
            headers={"Accept": "application/json,text/html", "User-Agent": "DirectCareerFinder/1.0"},
            follow_redirects=True,
            timeout=25.0,
        ) as client:
            for source in selected_sources:
                try:
                    if source == "yc":
                        records.extend(await _fetch_yc(client, limit))
                    elif source == "hn":
                        records.extend(await _fetch_hn(client, limit))
                    elif source == "dotai":
                        records.extend(await _fetch_dotai(client, limit))
                except (httpx.HTTPError, ValueError, KeyError) as exc:
                    errors.append(f"{source}: {exc}")

            companies = _dedupe_companies(records)
            sync_state["domains_found"] = len(companies)
            if skip_existing:
                existing = _existing_domains()
                companies = [company for company in companies if company[1].lower() not in existing]
            companies = companies[:limit]

            semaphore = asyncio.Semaphore(10)

            async def inspect_company(
                company: tuple[str, str, str | None],
            ) -> tuple[str, str, str, list[dict[str, Any]]] | None:
                name, domain, known_url = company
                found = await _find_career_page(client, domain, known_url, semaphore)
                if not found:
                    return None
                career_url, page_text = found
                jobs = await _extract_career_page_jobs(
                    client,
                    domain,
                    career_url,
                    page_text,
                    use_browser=use_browser,
                )
                return name, domain, career_url, jobs

            results = await asyncio.gather(
                *(inspect_company(company) for company in companies),
                return_exceptions=True,
            )
            sync_state["stage"] = "saving"
            for result in results:
                if isinstance(result, BaseException):
                    if not isinstance(result, asyncio.CancelledError):
                        errors.append(str(result))
                    continue
                if not result:
                    continue
                name, domain, career_url, jobs = result
                _save_company_and_jobs(name, domain, career_url, jobs)
                sync_state["pages_found"] += 1
                sync_state["jobs_saved"] += len(jobs)

        sync_state["stage"] = "complete_with_errors" if errors else "complete"
        sync_state["error"] = "; ".join(errors) if errors else None
    except asyncio.CancelledError:
        sync_state["stage"] = "cancelled"
        raise
    except Exception as exc:
        sync_state["stage"] = "failed"
        sync_state["error"] = str(exc)
    finally:
        sync_state["running"] = False
        sync_state["operation"] = None
        sync_state["last_run"] = datetime.now(timezone.utc).isoformat()


def _parse_multi(val: str) -> list[str]:
    values = []
    seen = set()
    for item in str(val or "").split(","):
        value = item.strip()
        if value and value.lower() != "all" and value.lower() not in seen:
            values.append(value)
            seen.add(value.lower())
    return values


def _existing_companies(
    source_ats: str,
    limit: int | None,
    only_missing: bool,
    letter: str,
) -> list[sqlite3.Row]:
    clauses = []
    params: list[Any] = []
    selected_ats = _parse_multi(source_ats)
    if selected_ats:
        placeholders = ", ".join("?" for _ in selected_ats)
        clauses.append(f"LOWER(ats) IN ({placeholders})")
        params.extend(value.lower() for value in selected_ats)
    letter_clause, letter_params = _letter_sql_clause(letter)
    clauses.append(letter_clause)
    params.extend(letter_params)
    clauses.append(
        """
        (
            COALESCE(career_checked_at, '') = ''
            OR (
                career_type IN ('not_found', 'js_only')
                AND datetime(career_checked_at) <= datetime('now', '-30 days')
            )
        )
        """
    )
    if only_missing:
        clauses.append("COALESCE(career_url, '') = ''")
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    order_by = (
        "COALESCE(career_checked_at, '') ASC, LOWER(name) ASC, "
        "LOWER(ats) ASC, LOWER(token) ASC"
    )
    limit_clause = " LIMIT ?" if limit is not None else ""
    if limit is not None:
        params.append(limit)
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(
            "SELECT ats, token, name, board_url, career_url, career_type, detected_ats "
            "FROM companies"
            f"{where} ORDER BY {order_by}"
            f"{limit_clause}",
            params,
        ).fetchall()


def _company_check_progress() -> tuple[int, int, int]:
    with sqlite3.connect(DB_PATH) as conn:
        total, checked = conn.execute(
            """
            SELECT COUNT(*),
                COALESCE(SUM(CASE WHEN COALESCE(career_checked_at, '') <> '' THEN 1 ELSE 0 END), 0)
            FROM companies
            """
        ).fetchone()
    total = total or 0
    checked = checked or 0
    return checked, total, max(0, total - checked)


def _career_type_counts() -> dict[str, int]:
    with sqlite3.connect(DB_PATH) as conn:
        return {
            str(career_type): count
            for career_type, count in conn.execute(
                """
                SELECT COALESCE(NULLIF(career_type, ''), 'unchecked'), COUNT(*)
                FROM companies
                GROUP BY COALESCE(NULLIF(career_type, ''), 'unchecked')
                """
            )
        }


def _verified_companies(
    source_ats: str,
    limit: int | None,
    include_unstructured: bool,
    include_js: bool = False,
    letter: str = "A",
    force: bool = False,
) -> tuple[list[sqlite3.Row], int, int]:
    clauses = ["COALESCE(career_checked_at, '') <> ''"]
    params: list[Any] = []
    selected_ats = _parse_multi(source_ats)
    if selected_ats:
        clauses.append(
            "LOWER(ats) IN (" + ", ".join("?" for _ in selected_ats) + ")"
        )
        params.extend(value.lower() for value in selected_ats)
    if letter != "all":
        letter_clause, letter_params = _letter_sql_clause(letter)
        clauses.append(letter_clause)
        params.extend(letter_params)
    career_types = ["ats_api", "ats_scrapers", "json_ld"]
    if include_unstructured:
        career_types.extend(("custom_html", "js_only"))
    clauses.append(
        "career_type IN (" + ", ".join("?" for _ in career_types) + ")"
    )
    params.extend(career_types)
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT ats, token, name, board_url, career_url, career_type, detected_ats,
                last_job_sync_at, board_status, consecutive_failures, last_verified_at,
                CASE WHEN datetime(COALESCE(last_job_sync_at, '')) >=
                    datetime('now', '-24 hours') THEN 1 ELSE 0 END AS synced_recent,
                CASE WHEN (
                    LOWER(COALESCE(board_status, 'active')) = 'dead_404'
                    OR COALESCE(consecutive_failures, 0) >= 3
                ) AND (
                    COALESCE(last_verified_at, '') = ''
                    OR datetime(last_verified_at) >= datetime('now', '-14 days')
                ) THEN 1 ELSE 0 END AS dead_recent
            FROM companies WHERE
            """
            + " AND ".join(clauses)
            + " ORDER BY COALESCE(last_job_sync_at, '') ASC, LOWER(name) ASC, "
              "LOWER(ats) ASC, LOWER(token) ASC",
            params,
        ).fetchall()

    due: list[sqlite3.Row] = []
    skipped_recent = 0
    skipped_dead = 0
    for row in rows:
        if row["dead_recent"]:
            skipped_dead += 1
            continue
        if row["synced_recent"] and not force:
            skipped_recent += 1
            continue
        due.append(row)
    if limit is not None:
        due = due[:limit]
    return due, skipped_recent, skipped_dead


def _stamp_company_job_sync(company: sqlite3.Row, *, success: bool, has_jobs: bool) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        if success:
            conn.execute(
                """
                UPDATE companies
                SET last_job_sync_at = CURRENT_TIMESTAMP,
                    last_verified_at = CURRENT_TIMESTAMP,
                    board_status = ?,
                    consecutive_failures = 0
                WHERE ats = ? AND token = ?
                """,
                ("active" if has_jobs else "empty", company["ats"], company["token"]),
            )
        else:
            conn.execute(
                """
                UPDATE companies
                SET last_job_sync_at = CURRENT_TIMESTAMP,
                    last_verified_at = CURRENT_TIMESTAMP,
                    board_status = 'error',
                    consecutive_failures = COALESCE(consecutive_failures, 0) + 1
                WHERE ats = ? AND token = ?
                """,
                (company["ats"], company["token"]),
            )


def _save_discovery_batch(
    results: list[tuple[sqlite3.Row, dict[str, str]]],
) -> None:
    if not results:
        return
    with sqlite3.connect(DB_PATH) as conn:
        conn.executemany(
            """
            UPDATE companies
            SET career_url = ?, career_type = ?, detected_ats = ?,
                career_checked_at = CURRENT_TIMESTAMP
            WHERE ats = ? AND token = ?
            """,
            [
                (
                    result["career_url"],
                    result["career_type"],
                    result["detected_ats"],
                    company["ats"],
                    company["token"],
                )
                for company, result in results
            ],
        )


async def _extract_ats_scraper_jobs(company: sqlite3.Row) -> list[dict[str, Any]]:
    if _ats_scrapers_search is None:
        raise RuntimeError("ats-scrapers is not installed")
    provider = str(company["detected_ats"] or "").strip().lower()
    if not provider:
        raise RuntimeError("ATS-scrapers discovery did not identify an ATS provider")

    from extra_sources_module import _normalize_ats_scrapers, _records

    raw_result = await asyncio.wait_for(
        asyncio.to_thread(
            _ats_scrapers_search,
            query=str(company["name"] or ""),
            ats=provider,
            remote=None,
            limit=250,
        ),
        timeout=35.0,
    )
    jobs = []
    career_url = str(company["career_url"] or "")
    descriptor = _ats_board_descriptor(career_url)
    for raw in _records(raw_result):
        normalized = _normalize_ats_scrapers(raw, provider)
        company_name = str(normalized.get("company_name") or "")
        if not _strong_company_name_overlap(str(company["name"] or ""), company_name):
            continue
        job = {
            "id": normalized.get("id", ""),
            "title": normalized.get("title", ""),
            "location": normalized.get("location", ""),
            "absolute_url": normalized.get("absolute_url", ""),
            "updated_at": normalized.get("updated_at", ""),
            "description": normalized.get("description", ""),
            "exp_min": normalized.get("exp_min"),
            "exp_max": normalized.get("exp_max"),
            "exp_label": normalized.get("exp_label", "Unspecified"),
            "_source_ats": str(normalized.get("ats") or provider).lower(),
            "_source_token": str(
                raw.get("company_slug")
                or raw.get("company_id")
                or (descriptor[1] if descriptor else "")
                or company["token"]
                or normalized.get("company_token")
            ),
            "_source_job_id": str(
                raw.get("job_id")
                or raw.get("external_id")
                or raw.get("id")
                or normalized.get("id")
                or ""
            ),
            "_source_board_url": str(normalized.get("board_url") or ""),
        }
        cleaned = _quality_gate_job(job)
        if cleaned and _job_matches_ai(
            cleaned["title"], cleaned["description"], cleaned["absolute_url"]
        ):
            jobs.append(cleaned)
    return jobs


async def _fetch_verified_company_jobs(
    client: httpx.AsyncClient,
    company: sqlite3.Row,
    *,
    include_unstructured: bool,
    use_browser: bool,
) -> list[dict[str, Any]]:
    career_url = str(company["career_url"] or "")
    career_type = str(company["career_type"] or "")
    detected_ats = str(company["detected_ats"] or "").lower()
    domain = _company_domain_from_url(career_url) or str(company["token"] or "")
    page = (
        await _fetch_page(
            client,
            career_url,
            allow_ats=_supported_ats_url(career_url),
            timeout=10.0,
        )
        if career_url
        else None
    )
    page_text = page[0].text if page else ""
    final_url = page[1] if page else career_url
    jobs: list[dict[str, Any]] = []

    if career_type == "ats_scrapers":
        jobs.extend(await _extract_ats_scraper_jobs(company))
    elif career_type == "ats_api":
        jobs.extend(
            await _extract_embedded_ats_jobs(
                client,
                domain,
                final_url,
                page_text,
                include_unstructured=False,
            )
        )
        if detected_ats:
            jobs = [
                job for job in jobs
                if not job.get("_source_ats")
                or str(job["_source_ats"]).lower() == detected_ats
            ]
    elif career_type == "json_ld" and page:
        jobs.extend(
            _extract_direct_jobs(
                domain,
                final_url,
                page_text,
                allow_ats_urls=True,
                include_anchors=False,
            )
        )
    elif career_type == "js_only" and use_browser and page:
        rendered = await _render_page_with_playwright(final_url)
        if rendered:
            jobs.extend(
                _extract_direct_jobs(
                    domain,
                    final_url,
                    rendered,
                    allow_ats_urls=True,
                    include_anchors=False,
                )
            )

    verified_domain = _company_domain_from_url(career_url)
    if not jobs and verified_domain:
        jobs.extend(await _extract_sitemap_jobs(client, verified_domain))

    if include_unstructured and career_url:
        jobs.extend(
            await _extract_career_page_jobs(
                client,
                domain,
                final_url or career_url,
                page_text,
                use_browser=use_browser,
            )
        )

    unique_jobs: dict[str, dict[str, Any]] = {}
    for job in jobs:
        key = str(job.get("absolute_url") or job.get("id") or "")
        if key:
            unique_jobs.setdefault(key, job)
    selected = list(unique_jobs.values())
    return await _enrich_job_details(client, domain, selected) if selected else []


def _save_structured_jobs(
    company: sqlite3.Row,
    jobs: list[dict[str, Any]],
) -> int:
    now = datetime.now(timezone.utc).isoformat()
    saved = 0
    touched_companies: set[tuple[str, str, str, str]] = set()
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        for raw_job in jobs:
            job = _quality_gate_job(raw_job)
            if not job:
                continue
            ats = re.sub(
                r"[^a-z0-9_-]+",
                "_",
                str(job.get("_source_ats") or "direct").strip().lower(),
            ).strip("_") or "direct"
            source_token = str(
                job.get("_source_token")
                or (company["token"] if ats != "direct" else "")
            ).strip()
            career_url = str(company["career_url"] or "")
            board_url = str(job.get("_source_board_url") or career_url)
            direct_domain = _company_domain_from_url(career_url) or str(
                company["token"] or ""
            )
            token = source_token or direct_domain
            if not token:
                continue

            absolute_url = job["absolute_url"]
            source_job_id = str(job.get("_source_job_id") or "")
            if ats == "direct":
                job_id = str(job.get("id") or "")
                token = direct_domain or token
            else:
                if not source_job_id:
                    source_job_id = hashlib.sha256(
                        absolute_url.encode("utf-8")
                    ).hexdigest()[:20]
                job_id = f"{ats}_{token}_{source_job_id}"

            same_ats_url = conn.execute(
                "SELECT id FROM jobs WHERE ats = ? AND company_token = ? AND absolute_url = ? LIMIT 1",
                (ats, token, absolute_url),
            ).fetchone()
            if same_ats_url:
                job_id = same_ats_url[0]

            direct_duplicate = None
            if ats != "direct":
                direct_duplicate = conn.execute(
                    "SELECT id, applied_status, first_seen_at FROM jobs "
                    "WHERE LOWER(ats) = 'direct' AND absolute_url = ? LIMIT 1",
                    (absolute_url,),
                ).fetchone()
            target = conn.execute(
                "SELECT id, first_seen_at FROM jobs WHERE id = ?",
                (job_id,),
            ).fetchone()

            if direct_duplicate and direct_duplicate["id"] != job_id:
                if target:
                    if (
                        not target["first_seen_at"]
                        and direct_duplicate["first_seen_at"]
                    ):
                        conn.execute(
                            "UPDATE jobs SET first_seen_at = ? "
                            "WHERE id = ? AND COALESCE(first_seen_at, '') = ''",
                            (direct_duplicate["first_seen_at"], target["id"]),
                        )
                    if direct_duplicate["applied_status"] == "applied":
                        conn.execute(
                            """
                            UPDATE jobs SET applied_status = 'applied'
                            WHERE id = ?
                                AND COALESCE(applied_status, 'not_applied') != 'applied'
                            """,
                            (target["id"],),
                        )
                    conn.execute(
                        "DELETE FROM jobs WHERE id = ? AND LOWER(ats) = 'direct'",
                        (direct_duplicate["id"],),
                    )
                else:
                    cursor = conn.execute(
                        """
                        UPDATE jobs SET
                            id = ?, ats = ?, company_token = ?, company_name = ?,
                            title = ?, location = ?, absolute_url = ?, updated_at = ?,
                            description = ?, exp_min = ?, exp_max = ?, exp_label = ?
                        WHERE id = ? AND LOWER(ats) = 'direct'
                        """,
                        (
                            job_id, ats, token, company["name"], job["title"],
                            job["location"], absolute_url, job.get("updated_at") or None,
                            job.get("description", ""), job.get("exp_min"),
                            job.get("exp_max"), job.get("exp_label", "Unspecified"),
                            direct_duplicate["id"],
                        ),
                    )
                    if cursor.rowcount:
                        saved += 1
                        touched_companies.add((ats, token, career_url, board_url))
                        continue

            cursor = conn.execute(
                """
                INSERT INTO jobs (
                    id, ats, company_token, company_name, title, location,
                    absolute_url, updated_at, description, exp_min, exp_max,
                    exp_label, applied_status, first_seen_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'not_applied', datetime('now'))
                ON CONFLICT(id) DO UPDATE SET
                    company_token = excluded.company_token,
                    company_name = excluded.company_name,
                    title = excluded.title,
                    location = excluded.location,
                    absolute_url = excluded.absolute_url,
                    updated_at = excluded.updated_at,
                    description = excluded.description,
                    exp_min = excluded.exp_min,
                    exp_max = excluded.exp_max,
                    exp_label = excluded.exp_label
                WHERE jobs.ats = excluded.ats
                """,
                (
                    job_id, ats, token, company["name"], job["title"],
                    job["location"], absolute_url, job.get("updated_at") or None,
                    job.get("description", ""), job.get("exp_min"),
                    job.get("exp_max"), job.get("exp_label", "Unspecified"),
                ),
            )
            saved += cursor.rowcount
            touched_companies.add((ats, token, career_url, board_url))

        for ats, token, career_url, board_url in touched_companies:
            conn.execute(
                """
                INSERT INTO companies (
                    ats, token, name, board_url, job_count, updated_at,
                    career_url, career_type, detected_ats, career_checked_at
                )
                VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?, ?)
                ON CONFLICT(ats, token) DO UPDATE SET
                    job_count = (
                        SELECT COUNT(*) FROM jobs
                        WHERE ats = ? AND company_token = ?
                    ),
                    updated_at = excluded.updated_at
                """,
                (
                    ats, token, company["name"], board_url or career_url, now,
                    career_url, company["career_type"], company["detected_ats"],
                    company["career_checked_at"], ats, token,
                ),
            )
    return saved


async def _run_career_discovery(
    source_ats: str,
    limit: int,
    use_browser: bool,
    letter: str,
    only_missing: bool = False,
) -> None:
    if sync_state["running"] and sync_state["stage"] != "queued":
        return
    sync_state.update({
        "running": True,
        "stage": "discovering career pages",
        "operation": "career_discovery",
        "current_company": "",
        "domains_found": 0,
        "pages_found": 0,
        "jobs_saved": 0,
        "error": None,
        "companies_checked": 0,
        "companies_synced": 0,
        "companies_failed": 0,
        "skipped_recent": 0,
        "skipped_dead": 0,
        "active_letter": "",
        "active_letter_total": 0,
    })
    errors: list[str] = []
    semaphore = asyncio.Semaphore(8)
    active_letter: str | None = None
    processed_count = 0
    matched_count = 0
    try:
        _init_database()
        with sqlite3.connect(DB_PATH) as conn:
            active_letter = _active_letter(conn, letter)
        sync_state["active_letter"] = active_letter
        async with httpx.AsyncClient(
            headers={"Accept": "application/json,text/html", "User-Agent": "DirectCareerFinder/1.0"},
            follow_redirects=True,
            timeout=12.0,
        ) as client:
            companies = _existing_companies(
                source_ats,
                limit or None,
                only_missing,
                active_letter,
            )
            matched_count = len(companies)
            sync_state["active_letter_total"] = len(companies)
            next_letter_label = (
                _next_letter_after(active_letter)
                if active_letter != "all"
                else ensure_direct_cursor()
            )
            _logger.info(
                "[DIRECT] Letter=%s | matched=%d | next_letter_after=%s",
                active_letter,
                matched_count,
                next_letter_label,
            )
            for offset in range(0, len(companies), 25):
                if sync_state["stop_requested"]:
                    break
                batch = companies[offset : offset + 25]

                async def inspect_company(
                    company: sqlite3.Row,
                ) -> tuple[sqlite3.Row, dict[str, str]]:
                    try:
                        async with semaphore:
                            sync_state["current_company"] = str(
                                company["name"] or company["token"]
                            )
                            result = await asyncio.wait_for(
                                _discover_company_career_page(
                                    client,
                                    company,
                                    use_browser=use_browser,
                                ),
                                timeout=55.0,
                            )
                            return company, result
                    except Exception as exc:
                        errors.append(f"{company['name']}: {exc}")
                        _logger.warning(
                            "Career discovery failed for %s: %s",
                            company["name"],
                            exc,
                        )
                        return company, {
                            "career_url": "",
                            "career_type": "not_found",
                            "detected_ats": "",
                        }

                sync_state["stage"] = (
                    f"Discovering letter {active_letter} "
                    f"({offset + 1}–{offset + len(batch)} / {len(companies)})"
                )
                results = await asyncio.gather(
                    *(inspect_company(company) for company in batch)
                )
                _save_discovery_batch(results)
                processed_count += len(results)
                sync_state["companies_checked"] += len(results)
                sync_state["pages_found"] += sum(
                    bool(result["career_url"]) for _, result in results
                )
                sync_state["domains_found"] += sum(
                    result["career_type"] != "not_found" for _, result in results
                )

        sync_state["stage"] = (
            "stopped"
            if sync_state["stop_requested"]
            else "complete_with_errors" if errors else "complete"
        )
        sync_state["error"] = "; ".join(errors[:20]) if errors else None
    except asyncio.CancelledError:
        sync_state["stage"] = "cancelled"
        raise
    except Exception as exc:
        sync_state["stage"] = "failed"
        sync_state["error"] = str(exc)
    finally:
        next_letter_after = active_letter or "A"
        if active_letter:
            try:
                with sqlite3.connect(DB_PATH) as conn:
                    if not sync_state["stop_requested"]:
                        next_letter_after = _advance_letter(conn, active_letter)
                    else:
                        next_letter_after = _get_next_letter(conn)
            except sqlite3.Error as exc:
                cursor_error = f"Unable to persist Direct Careers cursor: {exc}"
                _logger.exception(cursor_error)
                sync_state["stage"] = "failed"
                sync_state["error"] = (
                    f"{sync_state['error']}; {cursor_error}"
                    if sync_state["error"]
                    else cursor_error
                )
        if active_letter:
            _logger.info(
                "[DIRECT] Letter=%s | matched=%d | next_letter_after=%s",
                active_letter,
                matched_count,
                next_letter_after,
            )
        sync_state["running"] = False
        sync_state["operation"] = None
        sync_state["stop_requested"] = False
        sync_state["last_run"] = datetime.now(timezone.utc).isoformat()


async def _run_structured_sync(
    source_ats: str,
    limit: int,
    include_unstructured: bool,
    use_browser: bool,
    letter: str,
    force: bool = False,
) -> None:
    if sync_state["running"] and sync_state["stage"] != "queued":
        return
    sync_state.update({
        "running": True,
        "stage": "loading verified career pages",
        "operation": "career_sync",
        "current_company": "",
        "domains_found": 0,
        "pages_found": 0,
        "jobs_saved": 0,
        "error": None,
        "companies_checked": 0,
        "companies_synced": 0,
        "companies_failed": 0,
        "skipped_recent": 0,
        "skipped_dead": 0,
        "active_letter": "",
        "active_letter_total": 0,
    })
    errors: list[str] = []
    semaphore = asyncio.Semaphore(8)
    active_letter: str | None = None
    processed_count = 0
    matched_count = 0
    try:
        _init_database()
        with sqlite3.connect(DB_PATH) as conn:
            active_letter = "all" if letter == "all" else _active_letter(conn, letter)
        sync_state["active_letter"] = active_letter
        async with httpx.AsyncClient(
            headers={"Accept": "application/json,text/html", "User-Agent": "DirectCareerFinder/1.0"},
            follow_redirects=True,
            timeout=12.0,
        ) as client:
            companies, skipped_recent, skipped_dead = _verified_companies(
                source_ats,
                limit or None,
                include_unstructured,
                use_browser,
                active_letter,
                force,
            )
            sync_state["skipped_recent"] = skipped_recent
            sync_state["skipped_dead"] = skipped_dead
            matched_count = len(companies)
            sync_state["active_letter_total"] = len(companies)
            next_letter_label = (
                _next_letter_after(active_letter)
                if active_letter != "all"
                else ensure_direct_cursor()
            )
            _logger.info(
                "[DIRECT] Letter=%s | matched=%d | next_letter_after=%s",
                active_letter,
                matched_count,
                next_letter_label,
            )
            for offset in range(0, len(companies), 25):
                if sync_state["stop_requested"]:
                    break
                batch = companies[offset : offset + 25]

                async def sync_company(
                    company: sqlite3.Row,
                ) -> tuple[sqlite3.Row, list[dict[str, Any]], bool]:
                    try:
                        async with semaphore:
                            sync_state["current_company"] = str(
                                company["name"] or company["token"]
                            )
                            jobs = await asyncio.wait_for(
                                _fetch_verified_company_jobs(
                                    client,
                                    company,
                                    include_unstructured=include_unstructured,
                                    use_browser=use_browser,
                                ),
                                timeout=60.0,
                            )
                            return company, jobs, True
                    except Exception as exc:
                        errors.append(f"{company['name']}: {exc}")
                        _logger.warning(
                            "Structured career sync failed for %s: %s",
                            company["name"],
                            exc,
                        )
                        return company, [], False

                sync_state["stage"] = (
                    f"Syncing letter {active_letter} "
                    f"({offset + 1}–{offset + len(batch)} / {len(companies)})"
                )
                results = await asyncio.gather(
                    *(sync_company(company) for company in batch)
                )
                processed_count += len(results)
                for company, jobs, success in results:
                    try:
                        if success:
                            sync_state["jobs_saved"] += _save_structured_jobs(company, jobs)
                    except Exception as exc:
                        errors.append(f"{company['name']}: {exc}")
                        success = False
                    _stamp_company_job_sync(
                        company,
                        success=success,
                        has_jobs=bool(jobs),
                    )
                    if success:
                        sync_state["companies_synced"] += 1
                    else:
                        sync_state["companies_failed"] += 1
                sync_state["companies_checked"] += len(results)
                sync_state["pages_found"] += sum(
                    bool(company["career_url"]) for company, _, _ in results
                )
                sync_state["domains_found"] += len(results)

        sync_state["stage"] = (
            "stopped"
            if sync_state["stop_requested"]
            else "complete_with_errors" if errors else "complete"
        )
        sync_state["error"] = "; ".join(errors[:20]) if errors else None
    except asyncio.CancelledError:
        sync_state["stage"] = "cancelled"
        raise
    except Exception as exc:
        sync_state["stage"] = "failed"
        sync_state["error"] = str(exc)
    finally:
        next_letter_after = active_letter or "A"
        if active_letter and letter == "auto":
            try:
                with sqlite3.connect(DB_PATH) as conn:
                    if processed_count and not sync_state["stop_requested"]:
                        next_letter_after = _advance_letter(conn, active_letter)
                    else:
                        next_letter_after = _get_next_letter(conn)
            except sqlite3.Error as exc:
                cursor_error = f"Unable to persist Direct Careers cursor: {exc}"
                _logger.exception(cursor_error)
                sync_state["stage"] = "failed"
                sync_state["error"] = (
                    f"{sync_state['error']}; {cursor_error}"
                    if sync_state["error"]
                    else cursor_error
                )
        elif active_letter:
            try:
                with sqlite3.connect(DB_PATH) as conn:
                    next_letter_after = _get_next_letter(conn)
            except sqlite3.Error as exc:
                cursor_error = f"Unable to read Direct Careers cursor: {exc}"
                _logger.exception(cursor_error)
                sync_state["stage"] = "failed"
                sync_state["error"] = (
                    f"{sync_state['error']}; {cursor_error}"
                    if sync_state["error"]
                    else cursor_error
                )
        if active_letter:
            _logger.info(
                "[DIRECT] Letter=%s | matched=%d | next_letter_after=%s",
                active_letter,
                matched_count,
                next_letter_after,
            )
        sync_state["running"] = False
        sync_state["operation"] = None
        sync_state["stop_requested"] = False
        sync_state["last_run"] = datetime.now(timezone.utc).isoformat()


async def _auto_discovery_loop() -> None:
    sync_state["auto_enabled"] = False
    sync_state["stage"] = "career discovery is manual only"


async def _stop_auto_task() -> None:
    global _auto_task
    task = _auto_task
    _auto_task = None
    if task and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


def _queue_background_operation(
    background_tasks: BackgroundTasks,
    operation: str,
    task: Any,
    *args: Any,
) -> dict[str, Any]:
    if sync_state["running"]:
        return {"status": "already_running", "state": dict(sync_state)}
    sync_state.update({
        "running": True,
        "stage": "queued",
        "operation": operation,
        "stop_requested": False,
        "current_company": "",
        "domains_found": 0,
        "pages_found": 0,
        "jobs_saved": 0,
        "error": None,
        "active_letter": "",
        "active_letter_total": 0,
    })
    background_tasks.add_task(task, *args)
    return {"status": "started"}


@router.post("/discover")
async def start_career_discovery(
    background_tasks: BackgroundTasks,
    source_ats: str = Query("all"),
    limit: int = Query(500, ge=0, le=5000),
    use_browser: bool = Query(False),
    letter: str = Query("auto"),
) -> dict[str, Any]:
    selected_letter = _validated_letter(letter)
    return _queue_background_operation(
        background_tasks,
        "career_discovery",
        _run_career_discovery,
        source_ats.strip() or "all",
        limit,
        use_browser,
        selected_letter,
    )


@router.post("/sync")
async def start_direct_sync(
    background_tasks: BackgroundTasks,
    sources: str = Query(DEFAULT_SOURCES),
    limit: int | None = Query(None, ge=0, le=5000),
    skip_existing: bool = Query(True),
    use_browser: bool = Query(False),
    mode: str = Query("source_sync", pattern="^(source_sync|verified)$"),
    source_ats: str = Query("all"),
    include_unstructured: bool = Query(False),
    letter: str = Query("auto"),
    force: bool = Query(False),
) -> dict[str, Any]:
    if mode == "verified":
        selected_letter = "all" if letter.strip().lower() == "all" else _validated_letter(letter)
        return _queue_background_operation(
            background_tasks,
            "career_sync",
            _run_structured_sync,
            source_ats.strip() or "all",
            limit if limit is not None else 500,
            include_unstructured,
            use_browser,
            selected_letter,
            force,
        )
    limit = limit if limit is not None else 150
    if limit < 20:
        raise HTTPException(status_code=422, detail="limit must be between 20 and 5000 for source sync")
    selected = {source.strip().lower() for source in sources.split(",") if source.strip()}
    if not selected or selected - {"yc", "hn", "dotai"}:
        raise HTTPException(status_code=422, detail="sources must contain yc, hn, and/or dotai")
    return _queue_background_operation(
        background_tasks,
        "direct_sync",
        run_direct_sync,
        sources,
        limit,
        skip_existing,
        use_browser,
    )


@router.post("/enrich-db")
async def start_db_enrichment(
    background_tasks: BackgroundTasks,
    source_ats: str = Query("all"),
    limit: int = Query(500, ge=0, le=5000),
    only_missing: bool = Query(False),
    use_browser: bool = Query(False),
    letter: str = Query("auto"),
) -> dict[str, Any]:
    selected_letter = _validated_letter(letter)
    return _queue_background_operation(
        background_tasks,
        "career_discovery",
        _run_career_discovery,
        source_ats.strip() or "all",
        limit,
        use_browser,
        selected_letter,
        only_missing,
    )


@router.get("/cursor")
def get_direct_cursor() -> dict[str, Any]:
    _init_database()
    with sqlite3.connect(DB_PATH) as conn:
        next_letter = _get_next_letter(conn)
        letter_counts = _letter_counts(conn)
    return {
        "active_letter": (
            sync_state["active_letter"]
            if sync_state["running"]
            and sync_state["operation"] in {"career_discovery", "career_sync"}
            else None
        ),
        "next_letter": next_letter,
        "letter_counts": letter_counts,
    }


@router.post("/cursor")
def set_direct_cursor(letter: str = Query(...)) -> dict[str, Any]:
    if sync_state["running"]:
        raise HTTPException(
            status_code=409,
            detail="The Direct Careers cursor cannot be changed while an operation is running",
        )
    selected_letter = _validated_letter(letter)
    if selected_letter == "auto":
        raise HTTPException(status_code=422, detail="letter must be A-Z or '0-9'")
    _init_database()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO direct_sync_state (key, value)
            VALUES ('next_letter', ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (selected_letter,),
        )
        letter_counts = _letter_counts(conn)
    return {
        "active_letter": None,
        "next_letter": selected_letter,
        "letter_counts": letter_counts,
    }


@router.get("/status")
def get_direct_status() -> dict[str, Any]:
    _init_database()
    checked_total, total_companies, remaining = _company_check_progress()
    with sqlite3.connect(DB_PATH) as conn:
        next_letter = _get_next_letter(conn)
        letter_counts = _letter_counts(conn)
    return {
        **sync_state,
        "checked_total": checked_total,
        "total_companies": total_companies,
        "remaining": remaining,
        "companies_total": total_companies,
        "companies_checked": checked_total,
        "career_type_counts": _career_type_counts(),
        "active_letter": (
            sync_state["active_letter"]
            if sync_state["running"]
            and sync_state["operation"] in {"career_discovery", "career_sync"}
            else None
        ),
        "next_letter": next_letter,
        "letter_counts": letter_counts,
    }


@router.post("/stop")
def stop_direct_career_operation() -> dict[str, Any]:
    if (
        not sync_state["running"]
        or sync_state["operation"] not in {"career_discovery", "career_sync"}
    ):
        return {"status": "not_running"}
    sync_state["stop_requested"] = True
    sync_state["stage"] = "stopping after current batch"
    return {"status": "stopping"}


@router.post("/auto")
async def set_auto_discovery(
    enabled: bool,
    interval_hours: int = Query(12, ge=1, le=168),
) -> dict[str, Any]:
    sync_state["interval_hours"] = interval_hours
    sync_state["auto_enabled"] = False
    await _stop_auto_task()
    if enabled:
        sync_state["stage"] = "career discovery is manual only"
    return dict(sync_state)


