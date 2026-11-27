from __future__ import annotations

import asyncio
import hashlib
import html
import ipaddress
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
)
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
    return bool(shared) and len(shared) / min(len(company_words), len(candidate_words)) >= 0.6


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


async def _resolve_company_domain(
    client: httpx.AsyncClient,
    name: str,
    token: str,
    board_url: str,
) -> str | None:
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
        except (httpx.HTTPError, ValueError):
            pass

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
        return ", ".join(part for part in parts if part)
    if isinstance(value, str):
        return value.strip()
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
            return ", ".join(parts)
    name = value.get("name") or value.get("locationName") or value.get("displayName")
    if name:
        return str(name).strip()
    parts = [
        str(value[key]).strip()
        for key in ("city", "locality", "region", "state", "country")
        if value.get(key)
    ]
    return ", ".join(dict.fromkeys(parts))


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
        title_text = _normalize_job_title(title)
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
            location,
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

    for href, anchor_text in parser.anchors:
        title = _normalize_job_title(anchor_text)
        normalized = title.lower().strip(" .:-")
        if not title or normalized in {"all jobs", "careers", "jobs", "view all jobs", "view careers"}:
            continue
        add_job(title, "", "Unknown", href, "", require_ai=True)
    return jobs


async def _extract_embedded_ats_jobs(
    client: httpx.AsyncClient,
    domain: str,
    career_url: str,
    page_text: str,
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
        for feed_url in _ats_feed_urls(provider, slug, board_url):
            try:
                response = await client.get(feed_url, timeout=10.0)
                if response.status_code != 200:
                    continue
                try:
                    payload = response.json()
                except ValueError:
                    jobs.extend(
                        _extract_direct_jobs(
                            domain,
                            feed_url,
                            response.text,
                            allow_ats_urls=True,
                        )
                    )
                    continue
            except httpx.HTTPError:
                continue
            jobs.extend(
                _extract_ats_payload_jobs(
                    domain,
                    provider,
                    board_url,
                    payload,
                )
            )
            if jobs:
                break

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
        or ""
    )
    url = next(
        (
            record.get(key)
            for key in (
                "absolute_url", "jobUrl", "job_url", "hostedUrl", "url",
                "applyUrl", "apply_url", "url_path", "ref",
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
        }
        url = urljoin(board_url, detail_paths.get(provider, f"/jobs/{identifier}"))

    location_value = (
        record.get("location")
        or record.get("locationName")
        or record.get("location_name")
        or record.get("locations")
        or record.get("jobLocation")
        or categories.get("location")
        or record.get("workplace")
    )
    location = _location_text(location_value)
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
    return _direct_job(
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
        location = " ".join(match.group(1).split()).strip(" ,.-")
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
        title = _normalize_job_title(parser.title_parts[0] if parser.title_parts else "")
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
                    _infer_location(page[0].text),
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


def _valid_direct_job(job: dict[str, Any]) -> bool:
    return _valid_job_title(job.get("title")) and _is_job_detail_url(
        job.get("absolute_url"),
        allow_ats=True,
    )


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
                career_checked_at TEXT NOT NULL DEFAULT '',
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
            """
        )
        columns = {row[1] for row in conn.execute("PRAGMA table_info(companies)")}
        if "career_url" not in columns:
            try:
                conn.execute("ALTER TABLE companies ADD COLUMN career_url TEXT DEFAULT ''")
            except sqlite3.OperationalError:
                if "career_url" not in {
                    row[1] for row in conn.execute("PRAGMA table_info(companies)")
                }:
                    raise
        columns = {row[1] for row in conn.execute("PRAGMA table_info(companies)")}
        if "career_checked_at" not in columns:
            try:
                conn.execute(
                    "ALTER TABLE companies ADD COLUMN career_checked_at TEXT NOT NULL DEFAULT ''"
                )
            except sqlite3.OperationalError:
                if "career_checked_at" not in {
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
    jobs = [job for job in jobs if _valid_direct_job(job)]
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
    limit: int,
    only_missing: bool,
    only_unchecked: bool = True,
) -> list[sqlite3.Row]:
    clauses = []
    params: list[Any] = []
    selected_ats = _parse_multi(source_ats)
    if selected_ats:
        placeholders = ", ".join("?" for _ in selected_ats)
        clauses.append(f"LOWER(ats) IN ({placeholders})")
        params.extend(value.lower() for value in selected_ats)
    if only_missing:
        clauses.append("COALESCE(career_url, '') = ''")
    if only_unchecked:
        clauses.append("COALESCE(career_checked_at, '') = ''")
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(
            "SELECT ats, token, name, board_url FROM companies"
            f"{where} ORDER BY name COLLATE NOCASE LIMIT ?",
            [*params, limit],
        ).fetchall()


def _save_enrichment_result(
    company: sqlite3.Row,
    domain: str | None,
    career_url: str,
    jobs: list[dict[str, Any]],
) -> int:
    now = datetime.now(timezone.utc).isoformat()
    inserted = 0
    jobs = [job for job in jobs if _valid_direct_job(job)]
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            UPDATE companies
            SET career_url = CASE WHEN ? <> '' THEN ? ELSE career_url END,
                career_checked_at = ?
            WHERE ats = ? AND token = ?
            """,
            (career_url, career_url, now, company["ats"], company["token"]),
        )
        for job in jobs if domain else []:
            cursor = conn.execute(
                """
                INSERT INTO jobs (
                    id, ats, company_token, company_name, title, location,
                    absolute_url, updated_at, description, exp_min, exp_max, exp_label,
                    first_seen_at
                )
                VALUES (?, 'direct', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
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
                (
                    job["id"], domain, company["name"], job["title"], job["location"],
                    job["absolute_url"], job["updated_at"] or None, job["description"],
                    job["exp_min"], job["exp_max"], job["exp_label"],
                ),
            )
            inserted += cursor.rowcount

        if inserted and domain:
            conn.execute(
                """
                INSERT INTO companies (
                    ats, token, name, board_url, job_count, updated_at, career_url,
                    career_checked_at
                )
                VALUES ('direct', ?, ?, ?, 0, ?, ?, ?)
                ON CONFLICT(ats, token) DO UPDATE SET
                    name = excluded.name,
                    board_url = excluded.board_url,
                    updated_at = excluded.updated_at,
                    career_url = excluded.career_url,
                    career_checked_at = excluded.career_checked_at
                """,
                (domain, company["name"], career_url or domain, now, career_url, now),
            )
            conn.execute(
                """
                UPDATE companies
                SET job_count = (
                    SELECT COUNT(*) FROM jobs WHERE ats = 'direct' AND company_token = ?
                )
                WHERE ats = 'direct' AND token = ?
                """,
                (domain, domain),
            )
    return inserted


async def _run_db_enrichment(
    source_ats: str,
    limit: int,
    only_missing: bool,
    scrape_jobs: bool,
    only_unchecked: bool = True,
    use_browser: bool = False,
) -> None:
    if sync_state["running"] and sync_state["stage"] != "queued":
        return
    sync_state.update({
        "running": True,
        "stage": "loading companies",
        "domains_found": 0,
        "pages_found": 0,
        "jobs_saved": 0,
        "error": None,
        "companies_checked": 0,
    })
    errors = []
    try:
        _init_database()
        removed_jobs = cleanup_corrupt_direct_jobs()
        if removed_jobs:
            _logger.info("Removed %d invalid DIRECT jobs from the database", removed_jobs)
        companies = _existing_companies(source_ats, limit, only_missing, only_unchecked)
        with sqlite3.connect(DB_PATH) as conn:
            total, checked = conn.execute(
                """
                SELECT COUNT(*),
                    SUM(CASE WHEN COALESCE(career_checked_at, '') <> '' THEN 1 ELSE 0 END)
                FROM companies
                """
            ).fetchone()
        sync_state["companies_total"] = total or 0
        sync_state["companies_checked"] = checked or 0
        sync_state["stage"] = "resolving domains and career pages"
        semaphore = asyncio.Semaphore(8)
        async with httpx.AsyncClient(
            headers={"Accept": "application/json,text/html", "User-Agent": "DirectCareerFinder/1.0"},
            follow_redirects=True,
            timeout=25.0,
        ) as client:
            async def enrich_company(
                company: sqlite3.Row,
            ) -> None:
                async with semaphore:
                    domain = await _resolve_company_domain(
                        client,
                        str(company["name"] or ""),
                        str(company["token"] or ""),
                        str(company["board_url"] or ""),
                    )
                    if not domain:
                        _save_enrichment_result(company, None, "", [])
                        sync_state["companies_checked"] += 1
                        return
                    result = await _find_career_page_impl(
                        client,
                        domain,
                        None,
                        homepage_fallback=True,
                    )
                    if not result:
                        career_url, jobs = "", []
                    else:
                        career_url, page_text, is_career_page = result
                        sync_state["pages_found"] += 1
                        jobs = (
                            await _extract_career_page_jobs(
                                client,
                                domain,
                                career_url,
                                page_text,
                                use_browser=use_browser,
                            )
                            if scrape_jobs and is_career_page
                            else []
                        )
                    saved = _save_enrichment_result(company, domain, career_url, jobs)
                    sync_state["companies_checked"] += 1
                    sync_state["domains_found"] += 1
                    sync_state["jobs_saved"] += saved

            results = await asyncio.gather(
                *(enrich_company(company) for company in companies),
                return_exceptions=True,
            )
        sync_state["stage"] = "saving career pages and jobs"
        for result in results:
            if isinstance(result, BaseException):
                if not isinstance(result, asyncio.CancelledError):
                    errors.append(str(result))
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
        sync_state["last_run"] = datetime.now(timezone.utc).isoformat()


async def _auto_discovery_loop() -> None:
    while sync_state["auto_enabled"]:
        if not sync_state["running"]:
            await run_direct_sync(DEFAULT_SOURCES, 150, True)
        await asyncio.sleep(sync_state["interval_hours"] * 3600)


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


@router.post("/sync")
async def start_direct_sync(
    background_tasks: BackgroundTasks,
    sources: str = Query(DEFAULT_SOURCES),
    limit: int = Query(150, ge=20, le=5000),
    skip_existing: bool = Query(True),
    use_browser: bool = Query(False),
) -> dict[str, Any]:
    selected = {source.strip().lower() for source in sources.split(",") if source.strip()}
    if not selected or selected - {"yc", "hn", "dotai"}:
        raise HTTPException(status_code=422, detail="sources must contain yc, hn, and/or dotai")
    if sync_state["running"]:
        return {"status": "already_running", "state": dict(sync_state)}
    sync_state.update({
        "running": True,
        "stage": "queued",
        "domains_found": 0,
        "pages_found": 0,
        "jobs_saved": 0,
        "error": None,
    })
    background_tasks.add_task(run_direct_sync, sources, limit, skip_existing, use_browser)
    return {"status": "started"}


@router.post("/enrich-db")
async def start_db_enrichment(
    background_tasks: BackgroundTasks,
    source_ats: str = Query("all"),
    limit: int = Query(500, ge=1, le=5000),
    only_missing: bool = Query(False),
    scrape_jobs: bool = Query(True),
    only_unchecked: bool = Query(True),
    use_browser: bool = Query(False),
) -> dict[str, Any]:
    if sync_state["running"]:
        return {"status": "already_running", "state": dict(sync_state)}
    sync_state.update({
        "running": True,
        "stage": "queued",
        "domains_found": 0,
        "pages_found": 0,
        "jobs_saved": 0,
        "error": None,
    })
    background_tasks.add_task(
        _run_db_enrichment,
        source_ats.strip() or "all",
        limit,
        only_missing,
        scrape_jobs,
        only_unchecked,
        use_browser,
    )
    return {"status": "started"}


@router.get("/status")
def get_direct_status() -> dict[str, Any]:
    _init_database()
    with sqlite3.connect(DB_PATH) as conn:
        total, checked = conn.execute(
            """
            SELECT COUNT(*),
                SUM(CASE WHEN COALESCE(career_checked_at, '') <> '' THEN 1 ELSE 0 END)
            FROM companies
            """
        ).fetchone()
    return {
        **sync_state,
        "companies_total": total or 0,
        "companies_checked": checked or 0,
    }


@router.post("/auto")
async def set_auto_discovery(
    enabled: bool,
    interval_hours: int = Query(12, ge=1, le=168),
) -> dict[str, Any]:
    global _auto_task
    sync_state["interval_hours"] = interval_hours
    if enabled:
        sync_state["auto_enabled"] = True
        if _auto_task is None or _auto_task.done():
            _auto_task = asyncio.create_task(_auto_discovery_loop())
    else:
        sync_state["auto_enabled"] = False
        await _stop_auto_task()
    return dict(sync_state)


