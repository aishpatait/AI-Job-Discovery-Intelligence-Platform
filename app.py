from __future__ import annotations

import asyncio
import html
import io
import json
import logging
import os
import re
import sqlite3
import xml.etree.ElementTree as ET
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urljoin, urlparse

import httpx
from fastapi import BackgroundTasks, FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, StreamingResponse
import direct_careers_module
import extra_sources_module
import freehire_module
import job_boards_module
from sync_tracking import due_sources, mark_sources_synced
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "ats_finder.db"
WAYBACK_HEADERS = {
    "Accept": "application/json",
    "User-Agent": "ATS-Project-Fetcher/1.0 (+https://github.com/local/ats-project)",
}
_logger = logging.getLogger(__name__)
AUTO_FETCH_SOURCES = (
    "Core ATS live sync",
    "Extra Sources",
    "Himalayas / Remotive",
    "Freehire",
    "Direct Careers",
)
auto_fetch_state: dict[str, Any] = {
    "running": False,
    "scheduled": True,
    "enabled": True,
    "cooldown_hours": 24,
    "step": 0,
    "total_steps": len(AUTO_FETCH_SOURCES),
    "current_source": "",
    "completed_sources": [],
    "errors": [],
    "last_run": "",
    "stop_requested": False,
}
_auto_fetch_task: asyncio.Task | None = None


@asynccontextmanager
async def lifespan(_: FastAPI):
    global _auto_fetch_task
    init_db()
    direct_careers_module.ensure_direct_cursor()
    _auto_fetch_task = asyncio.create_task(_startup_auto_fetch())
    try:
        yield
    finally:
        if _auto_fetch_task and not _auto_fetch_task.done():
            _auto_fetch_task.cancel()
            try:
                await _auto_fetch_task
            except asyncio.CancelledError:
                pass


app = FastAPI(
    title="Multi-ATS Company & Job Finder (Global + India)",
    lifespan=lifespan,
)
app.include_router(freehire_module.router)
app.include_router(extra_sources_module.router)
app.include_router(job_boards_module.router)
app.include_router(direct_careers_module.router)

IGNORED_SLUGS = {
    "embed", "users", "sessions", "assets", "robots.txt", "sitemap.xml",
    "favicon.ico", "api", "jobs", "applications", "auth", "login", "static",
    "privacy", "terms", "postings", "apply", "search", "www", "app", "help",
    "blog", "docs", "status", "cdn", "j", "signup", "careers", "support",
    "csdemo", "demo", "test", "sandbox",
}
TOKEN_RE = re.compile(r"^[a-zA-Z0-9_.-]{2,80}$")
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)

ATS_CONFIG = {
    # Global
    "greenhouse": {
        "patterns": ("boards.greenhouse.io/*", "job-boards.greenhouse.io/*"),
        "exclude": (".*/jobs/.*", ".*/embed/.*"),
    },
    "ashby": {
        "patterns": ("jobs.ashbyhq.com/*",),
        "exclude": (".*/[0-9a-f]{8}-[0-9a-f]{4}-.*", ".*/application.*"),
    },
    "lever": {
        "patterns": ("jobs.lever.co/*",),
        "exclude": (".*/[0-9a-f]{8}-[0-9a-f]{4}-.*", ".*/apply.*"),
    },
    "smartrecruiters": {
        "patterns": ("jobs.smartrecruiters.com/*", "careers.smartrecruiters.com/*"),
        "exclude": (".*/[0-9]{6,}-.*",),
    },
    "workable": {
        "patterns": ("apply.workable.com/*",),
        "exclude": (".*/j/.*", ".*/apply.*"),
    },
    "recruitee": {
        "patterns": ("*.recruitee.com",),
        "exclude": (),
    },
    "pinpoint": {
        "patterns": ("*.pinpointhq.com",),
        "exclude": (),
    },
    "bamboohr": {
        "patterns": ("*.bamboohr.com",),
        "exclude": (),
    },
    "breezy": {
        "patterns": ("*.breezy.hr",),
        "exclude": (),
    },
    "teamtailor": {
        "patterns": ("*.teamtailor.com",),
        "exclude": (),
    },
    # India-focused
    "keka": {
        "patterns": ("*.keka.com",),
        "exclude": (),
    },
    "zohorecruit": {
        "patterns": ("*.zohorecruit.in",),
        "exclude": (),
    },
    "kula": {
        "patterns": ("careers.kula.ai/*",),
        "exclude": (".*/[0-9]+-.*", ".*/jobs/.*"),
    },
    "darwinbox": {
        "patterns": ("*.darwinbox.in", "*.darwinbox.com"),
        "exclude": (),
    },
}

INDIAN_ATS = ("keka", "zohorecruit", "kula", "darwinbox")

crawl_state = {
    "running": False,
    "stage": "idle",
    "operation": None,
    "tokens_found": 0,
    "verified_checked": 0,
    "active_companies": 0,
    "companies_synced": 0,
    "companies_failed": 0,
    "skipped_recent": 0,
    "skipped_dead": 0,
    "error": None,
}


def _sqlite_experience_bucket(
    title: str | None,
    description: str | None,
    exp_min: int | float | None,
    exp_max: int | float | None,
    stored_label: str | None,
) -> str:
    return _experience_bucket(
        str(title or ""),
        str(description or ""),
        exp_min,
        exp_max,
        str(stored_label or ""),
    )


def _sqlite_experience_band(
    title: str | None,
    description: str | None,
    exp_min: int | float | None,
    exp_max: int | float | None,
) -> str | None:
    return _experience_band(
        str(title or ""),
        str(description or ""),
        exp_min,
        exp_max,
    )


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.create_function(
        "EXPERIENCE_BUCKET", 5, _sqlite_experience_bucket
    )
    conn.create_function("EXPERIENCE_BAND", 4, _sqlite_experience_band)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=30000;")
    return conn


def init_db() -> None:
    with get_db() as conn:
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
            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_companies_ats ON companies(ats);
            CREATE INDEX IF NOT EXISTS idx_jobs_ats_company ON jobs(ats, company_token);
            CREATE INDEX IF NOT EXISTS idx_jobs_title ON jobs(title);
            CREATE INDEX IF NOT EXISTS idx_jobs_location ON jobs(location);
            """
        )
        company_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(companies)")
        }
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
            if column not in company_columns:
                try:
                    conn.execute(statement)
                except sqlite3.OperationalError:
                    if column not in {
                        row["name"] for row in conn.execute("PRAGMA table_info(companies)")
                    }:
                        raise
        job_columns = {row["name"] for row in conn.execute("PRAGMA table_info(jobs)")}
        migrations = {
            "description": "ALTER TABLE jobs ADD COLUMN description TEXT NOT NULL DEFAULT ''",
            "exp_min": "ALTER TABLE jobs ADD COLUMN exp_min INTEGER",
            "exp_max": "ALTER TABLE jobs ADD COLUMN exp_max INTEGER",
            "exp_label": "ALTER TABLE jobs ADD COLUMN exp_label TEXT NOT NULL DEFAULT 'Unspecified'",
            "first_seen_at": "ALTER TABLE jobs ADD COLUMN first_seen_at TEXT NOT NULL DEFAULT ''",
        }
        for column, statement in migrations.items():
            if column not in job_columns:
                conn.execute(statement)
        try:
            conn.execute(
                "ALTER TABLE jobs ADD COLUMN applied_status TEXT DEFAULT 'not_applied'"
            )
        except sqlite3.OperationalError:
            if "applied_status" not in {
                row["name"] for row in conn.execute("PRAGMA table_info(jobs)")
            }:
                raise
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_jobs_first_seen_at ON jobs(first_seen_at)"
        )
        conn.executemany(
            "INSERT OR IGNORE INTO app_settings (key, value) VALUES (?, ?)",
            (
                ("auto_fetch_enabled", "true"),
                ("auto_fetch_cooldown_hours", "24"),
                ("auto_fetch_last_run", ""),
                ("auto_fetch_cooldown_user_set", "false"),
            ),
        )
        conn.execute(
            """
            UPDATE app_settings SET value = '24'
            WHERE key = 'auto_fetch_cooldown_hours' AND value = '6'
                AND COALESCE(
                    (SELECT value FROM app_settings WHERE key = 'auto_fetch_cooldown_user_set'),
                    'false'
                ) != 'true'
            """
        )


init_db()


def _app_settings() -> dict[str, str]:
    with get_db() as conn:
        return {
            row["key"]: row["value"]
            for row in conn.execute(
                "SELECT key, value FROM app_settings"
            ).fetchall()
        }


def _effective_auto_fetch_enabled(settings: dict[str, str]) -> bool:
    if os.getenv("AUTO_FETCH_ON_STARTUP", "").strip().lower() == "false":
        return False
    return settings.get("auto_fetch_enabled", "true").strip().lower() == "true"


def _recent_auto_fetch(last_run: str, cooldown_hours: int) -> bool:
    if not last_run:
        return False
    try:
        last_completed = datetime.fromisoformat(last_run.strip().replace("Z", "+00:00"))
    except ValueError:
        _logger.warning("Ignoring invalid auto-fetch timestamp %r", last_run)
        return False
    if last_completed.tzinfo is None:
        last_completed = last_completed.replace(tzinfo=timezone.utc)
    elapsed = datetime.now(timezone.utc) - last_completed.astimezone(timezone.utc)
    return elapsed.total_seconds() < cooldown_hours * 3600


async def _run_auto_fetch_step(
    source_name: str,
    callback: Any,
    *args: Any,
    source_state: dict[str, Any] | None = None,
) -> bool:
    while source_state and source_state.get("running"):
        if auto_fetch_state["stop_requested"]:
            return False
        auto_fetch_state["current_source"] = f"{source_name} (waiting for manual sync)"
        await asyncio.sleep(1)
    if auto_fetch_state["stop_requested"]:
        return False
    auto_fetch_state["current_source"] = source_name
    try:
        await callback(*args)
        return True
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        error = f"{source_name}: {exc}"
        if error not in auto_fetch_state["errors"]:
            auto_fetch_state["errors"].append(error)
        _logger.exception("Startup auto-fetch failed for %s", source_name)
        return False


def _record_auto_fetch_error(source_name: str, message: str) -> None:
    error = f"{source_name}: {message}"
    if error not in auto_fetch_state["errors"]:
        auto_fetch_state["errors"].append(error)


async def _run_auto_fetch_sources() -> None:
    completed = False
    auto_fetch_state.update({
        "running": True,
        "scheduled": False,
        "step": 0,
        "current_source": "",
        "completed_sources": [],
        "errors": [],
        "stop_requested": False,
    })
    try:
        steps = (
            (
                "Core ATS live sync",
                run_live_job_sync,
                (False, "all", 20000),
            ),
            ("Extra Sources", None, ()),
            (
                "Himalayas / Remotive",
                job_boards_module._run_sync,
                ("both", "", "IN", True, 100),
            ),
            (
                "Freehire",
                freehire_module._run_sync,
                ("", "IN", False, 100),
            ),
            ("Direct Careers", None, ()),
        )
        for index, (source_name, callback, args) in enumerate(steps, start=1):
            if auto_fetch_state["stop_requested"]:
                break
            auto_fetch_state["step"] = index
            if callback:
                source_state = (
                    job_boards_module.sync_state
                    if source_name == "Himalayas / Remotive"
                    else freehire_module.sync_state
                    if source_name == "Freehire"
                    else crawl_state
                    if source_name == "Core ATS live sync"
                    else None
                )
                source_completed = await _run_auto_fetch_step(
                    source_name,
                    callback,
                    *args,
                    source_state=source_state,
                )
                state = crawl_state if source_name == "Core ATS live sync" else None
                if state and state.get("error"):
                    _record_auto_fetch_error(source_name, str(state["error"]))
            elif source_name == "Extra Sources":
                extra_sources = [
                    ("ATS Scrapers", "ats_scrapers", extra_sources_module._ats_scrapers_search is not None),
                    ("RemoteOK", "remoteok", True),
                    ("Arbeitnow", "arbeitnow", True),
                    ("JobSpy", "jobspy", extra_sources_module._jobspy_scrape_jobs is not None),
                ]
                for label, source, available in extra_sources:
                    if auto_fetch_state["stop_requested"]:
                        break
                    if not available:
                        continue
                    await _run_auto_fetch_step(
                        f"Extra Sources — {label}",
                        extra_sources_module._run_sync,
                        source,
                        "naukri,linkedin,indeed",
                        "AI Engineer",
                        "India",
                        72,
                        False,
                        50,
                        source_state=extra_sources_module.sync_state,
                    )
                    error = extra_sources_module.sync_state.get("error")
                    if error:
                        _record_auto_fetch_error(f"Extra Sources — {label}", str(error))
                if not auto_fetch_state["stop_requested"]:
                    auto_fetch_state["completed_sources"].append(source_name)
            elif source_name == "Direct Careers":
                await _run_auto_fetch_step(
                    "Direct Careers — live jobs",
                    direct_careers_module._run_structured_sync,
                    "all",
                    5000,
                    False,
                    False,
                    "all",
                    False,
                    source_state=direct_careers_module.sync_state,
                )
                sync_error = direct_careers_module.sync_state.get("error")
                if sync_error:
                    _record_auto_fetch_error(
                        "Direct Careers — live jobs",
                        str(sync_error),
                    )
                if not auto_fetch_state["stop_requested"]:
                    auto_fetch_state["completed_sources"].append(source_name)
            if source_name in {"Core ATS live sync", "Himalayas / Remotive", "Freehire"}:
                module_state = (
                    job_boards_module.sync_state
                    if source_name == "Himalayas / Remotive"
                    else freehire_module.sync_state
                    if source_name == "Freehire"
                    else None
                )
                if module_state and module_state.get("error"):
                    _record_auto_fetch_error(source_name, str(module_state["error"]))
            if (
                source_name in {"Core ATS live sync", "Himalayas / Remotive", "Freehire"}
                and source_completed
            ):
                auto_fetch_state["completed_sources"].append(source_name)
        completed = True
    except asyncio.CancelledError:
        raise
    finally:
        if completed:
            with get_db() as conn:
                conn.execute(
                    "UPDATE app_settings SET value = CURRENT_TIMESTAMP WHERE key = 'auto_fetch_last_run'"
                )
                conn.commit()
            auto_fetch_state["last_run"] = _app_settings().get("auto_fetch_last_run", "")
        auto_fetch_state["running"] = False
        auto_fetch_state["scheduled"] = False
        auto_fetch_state["current_source"] = ""


async def _startup_auto_fetch() -> None:
    await asyncio.sleep(3)
    settings = _app_settings()
    try:
        cooldown_hours = max(
            1,
            min(720, int(settings.get("auto_fetch_cooldown_hours", "24"))),
        )
    except ValueError:
        cooldown_hours = 24
        _logger.warning("Invalid auto-fetch cooldown; using 24 hours")
    enabled = _effective_auto_fetch_enabled(settings)
    auto_fetch_state.update({
        "enabled": enabled,
        "cooldown_hours": cooldown_hours,
        "last_run": settings.get("auto_fetch_last_run", ""),
        "scheduled": False,
    })
    if not enabled:
        auto_fetch_state["current_source"] = "disabled"
        return
    if _recent_auto_fetch(auto_fetch_state["last_run"], cooldown_hours):
        auto_fetch_state["current_source"] = "skipped (recent sync)"
        return
    await _run_auto_fetch_sources()


@app.get("/api/auto-fetch/status")
def get_auto_fetch_status() -> dict[str, Any]:
    settings = _app_settings()
    try:
        cooldown_hours = max(
            1,
            min(720, int(settings.get("auto_fetch_cooldown_hours", "24"))),
        )
    except ValueError:
        cooldown_hours = 24
    return {
        "running": auto_fetch_state["running"],
        "enabled": _effective_auto_fetch_enabled(settings),
        "cooldown_hours": cooldown_hours,
        "step": auto_fetch_state["step"],
        "total_steps": auto_fetch_state["total_steps"],
        "current_source": auto_fetch_state["current_source"],
        "completed_sources": list(auto_fetch_state["completed_sources"]),
        "errors": list(auto_fetch_state["errors"]),
        "last_run": settings.get("auto_fetch_last_run", ""),
        "scheduled": auto_fetch_state["scheduled"],
    }


@app.post("/api/auto-fetch/stop")
def stop_auto_fetch() -> dict[str, str]:
    if not auto_fetch_state["running"]:
        return {"status": "not_running"}
    auto_fetch_state["stop_requested"] = True
    return {"status": "stopping"}


@app.post("/api/auto-fetch/config")
def configure_auto_fetch(
    enabled: bool = Query(...),
    cooldown_hours: int = Query(24, ge=1, le=720),
) -> dict[str, Any]:
    with get_db() as conn:
        conn.executemany(
            """
            INSERT INTO app_settings (key, value)
            VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (
                ("auto_fetch_enabled", "true" if enabled else "false"),
                ("auto_fetch_cooldown_hours", str(cooldown_hours)),
                ("auto_fetch_cooldown_user_set", "true"),
            ),
        )
        conn.commit()
    auto_fetch_state["enabled"] = (
        enabled and os.getenv("AUTO_FETCH_ON_STARTUP", "").strip().lower() != "false"
    )
    auto_fetch_state["cooldown_hours"] = cooldown_hours
    return get_auto_fetch_status()


def extract_token(ats: str, raw_url: str) -> str | None:
    try:
        parsed = urlparse(raw_url)
        host = parsed.netloc.lower().split(":")[0]
        parts = [p for p in parsed.path.split("/") if p]
        candidate = None

        if ats == "greenhouse" and host.endswith("greenhouse.io") and parts:
            candidate = (parse_qs(parsed.query).get("for") or [None])[0] if parts[0].lower() == "embed" else parts[0]
        elif ats == "ashby" and host == "jobs.ashbyhq.com" and parts:
            candidate = parts[0]
        elif ats == "lever" and host == "jobs.lever.co" and parts:
            candidate = parts[0]
        elif ats == "smartrecruiters" and host in ("jobs.smartrecruiters.com", "careers.smartrecruiters.com") and parts:
            candidate = parts[0]
        elif ats == "workable" and host == "apply.workable.com" and parts:
            candidate = parts[0]
        elif ats == "kula" and host == "careers.kula.ai" and parts:
            candidate = parts[0]
        elif ats in ("recruitee", "keka", "zohorecruit", "darwinbox", "pinpoint", "bamboohr", "breezy", "teamtailor"):
            suffixes = {
                "recruitee": (".recruitee.com",),
                "keka": (".keka.com",),
                "zohorecruit": (".zohorecruit.in",),
                "darwinbox": (".darwinbox.in", ".darwinbox.com"),
                "pinpoint": (".pinpointhq.com",),
                "bamboohr": (".bamboohr.com",),
                "breezy": (".breezy.hr",),
                "teamtailor": (".teamtailor.com",),
            }[ats]
            for suffix in suffixes:
                if host.endswith(suffix):
                    sub = host[: -len(suffix)]
                    if sub and "." not in sub:
                        candidate = sub
                    break

        if not candidate:
            return None
        candidate = candidate.strip()
        if ats not in ("ashby", "smartrecruiters"):
            candidate = candidate.lower()
        if candidate.lower() in IGNORED_SLUGS or not TOKEN_RE.match(candidate):
            return None
        return candidate
    except Exception:
        return None


def _expand_prefixes(spec: str) -> list[str]:
    prefixes: list[str] = []
    seen: set[str] = set()
    for item in spec.split(","):
        part = item.strip().lower()
        if re.fullmatch(r"[a-z0-9]", part):
            expanded = [part]
        elif re.fullmatch(r"[a-z0-9]-[a-z0-9]", part):
            start, end = part[0], part[2]
            if start.isalpha() != end.isalpha() or start > end:
                raise ValueError(f"Invalid prefix range: {item}")
            expanded = [chr(code) for code in range(ord(start), ord(end) + 1)]
        else:
            raise ValueError(f"Invalid prefix specification: {item}")
        for prefix in expanded:
            if prefix not in seen:
                prefixes.append(prefix)
                seen.add(prefix)
    if not prefixes:
        raise ValueError("At least one prefix is required")
    return prefixes


def _prefix_pattern(pattern: str, prefix: str) -> str:
    if pattern.startswith("*."):
        return f"{prefix}*.{pattern[2:]}"
    if "/" in pattern and pattern.endswith("*"):
        return f"{pattern[:-1]}{prefix}*"
    return pattern


async def _get_cdx_response(
    client: httpx.AsyncClient, url: str, params: list[tuple[str, str]]
) -> httpx.Response:
    retry_statuses = {429, 502, 503, 504}
    is_wayback = urlparse(url).hostname == "web.archive.org"
    if is_wayback:
        retry_statuses.add(403)
    for attempt in range(3):
        request_options = {"headers": WAYBACK_HEADERS} if is_wayback else {}
        response = await client.get(url, params=params, timeout=60.0, **request_options)
        if response.status_code not in retry_statuses or attempt == 2:
            if is_wayback and response.status_code in {403, 429}:
                _logger.warning(
                    "Internet Archive CDX request was blocked with HTTP %s after retries",
                    response.status_code,
                )
            return response
        await asyncio.sleep(2**attempt if is_wayback else 3.0)
    return response


async def fetch_cdx(
    client: httpx.AsyncClient,
    ats: str,
    limit: int,
    source: str,
    cdx_api: str | None,
    prefix: str | None = None,
    deep: bool = False,
) -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    seen: set[str] = set()
    cfg = ATS_CONFIG[ats]
    call_number = 0

    for pattern in cfg["patterns"]:
        query_patterns = [pattern] if prefix is None else [_prefix_pattern(pattern, prefix)]
        if prefix is not None and ats in ("ashby", "smartrecruiters"):
            upper_pattern = _prefix_pattern(pattern, prefix.upper())
            if upper_pattern not in query_patterns:
                query_patterns.append(upper_pattern)

        for query_pattern in query_patterns:
            if source in ("commoncrawl", "both") and cdx_api:
                params = [("url", query_pattern), ("output", "json"), ("fl", "url"), ("filter", "status:200"), ("limit", str(limit))]
                params += [("filter", f"!url:{ex}") for ex in cfg["exclude"]]
                try:
                    if deep and call_number:
                        await asyncio.sleep(1.0)
                    call_number += 1
                    resp = await _get_cdx_response(client, cdx_api, params)
                    if resp.status_code == 200:
                        for line in resp.text.splitlines():
                            if line.strip():
                                try:
                                    tok = extract_token(ats, json.loads(line).get("url", ""))
                                    if tok:
                                        key = tok if ats in ("ashby", "smartrecruiters") else tok.lower()
                                        if key not in seen:
                                            seen.add(key)
                                            found.add((ats, tok))
                                except json.JSONDecodeError:
                                    pass
                except httpx.HTTPError:
                    pass

            if source in ("wayback", "both"):
                params = [("url", query_pattern), ("output", "json"), ("fl", "original"), ("collapse", "urlkey"), ("filter", "statuscode:200"), ("limit", str(limit))]
                params += [("filter", f"!original:{ex}") for ex in cfg["exclude"]]
                try:
                    if deep and call_number:
                        await asyncio.sleep(1.0)
                    call_number += 1
                    resp = await _get_cdx_response(client, "https://web.archive.org/cdx/search/cdx", params)
                    if resp.status_code == 200:
                        for row in resp.json()[1:]:
                            if row:
                                tok = extract_token(ats, row[0])
                                if tok:
                                    key = tok if ats in ("ashby", "smartrecruiters") else tok.lower()
                                    if key not in seen:
                                        seen.add(key)
                                        found.add((ats, tok))
                except (httpx.HTTPError, ValueError):
                    pass
    return found


def _save_company_and_jobs(ats: str, token: str, name: str, board_url: str, jobs: list[dict]) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO companies (ats, token, name, board_url, job_count, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(ats, token) DO UPDATE SET
                name=excluded.name, board_url=excluded.board_url,
                job_count=excluded.job_count, updated_at=excluded.updated_at
            """,
            (ats, token, name, board_url, len(jobs), now),
        )
        existing_jobs = {
            row["id"]: (row["applied_status"], row["first_seen_at"])
            for row in conn.execute(
                "SELECT id, applied_status, first_seen_at FROM jobs WHERE ats = ? AND company_token = ?",
                (ats, token),
            )
        }
        conn.execute("DELETE FROM jobs WHERE ats = ? AND company_token = ?", (ats, token))
        if jobs:
            conn.executemany(
                """
                INSERT INTO jobs
                (id, ats, company_token, company_name, title, location, absolute_url, updated_at, description, applied_status, first_seen_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, COALESCE(NULLIF(?, ''), datetime('now')))
                ON CONFLICT(id) DO UPDATE SET
                    ats = excluded.ats,
                    company_token = excluded.company_token,
                    company_name = excluded.company_name,
                    title = excluded.title,
                    location = excluded.location,
                    absolute_url = excluded.absolute_url,
                    updated_at = excluded.updated_at,
                    description = excluded.description,
                    first_seen_at = COALESCE(NULLIF(jobs.first_seen_at, ''), excluded.first_seen_at)
                """,
                [
                    (
                        f"{ats}_{token}_{j['id']}", ats, token, name, j["title"],
                        j["location"], j["url"], j["updated_at"], j.get("desc", ""),
                        (existing_jobs.get(f"{ats}_{token}_{j['id']}") or ("not_applied", ""))[0] or "not_applied",
                        (existing_jobs.get(f"{ats}_{token}_{j['id']}") or ("", ""))[1] or "",
                    )
                    for j in jobs
                ],
            )


def _make_job(
    jid: str | int | None,
    title: str | None,
    location: str,
    url: str,
    updated_at: str | None = "",
    desc: str | None = "",
) -> dict[str, str]:
    return {
        "id": str(jid or ""),
        "title": str(title or "").strip(),
        "location": str(location or "Unknown").strip(),
        "url": str(url or ""),
        "updated_at": str(updated_at or ""),
        "desc": str(desc or ""),
    }


def _fmt_loc(parts: list[str | None], remote: bool = False, default: str = "Unknown") -> str:
    loc = ", ".join(p.strip() for p in parts if p and str(p).strip())
    if remote:
        loc = f"{loc} (Remote)" if loc else "Remote"
    return loc or default


def _html_title(text: str, fallback: str) -> str:
    m = re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S)
    if not m:
        return fallback
    cleaned = html.unescape(re.sub(r"\s+", " ", m.group(1))).strip()
    cleaned = re.sub(r"\s*[-|]\s*(Careers|Jobs|Openings|Keka|Zoho Recruit|Kula|Darwinbox).*$", "", cleaned, flags=re.I)
    cleaned = re.sub(r"^Jobs at\s+", "", cleaned, flags=re.I).strip()
    return cleaned or fallback


def _record_company_health(
    ats: str,
    token: str,
    *,
    success: bool,
    has_jobs: bool = False,
    dead_404: bool = False,
    live_sync: bool = False,
) -> None:
    if success:
        status = "active" if has_jobs else "empty"
        with get_db() as conn:
            conn.execute(
                """
                UPDATE companies
                SET last_verified_at = CURRENT_TIMESTAMP,
                    last_job_sync_at = CASE WHEN ? THEN CURRENT_TIMESTAMP ELSE last_job_sync_at END,
                    board_status = ?,
                    consecutive_failures = 0
                WHERE ats = ? AND token = ?
                """,
                (int(live_sync), status, ats, token),
            )
        return

    status = "dead_404" if dead_404 else "error"
    with get_db() as conn:
        conn.execute(
            """
            UPDATE companies
            SET last_verified_at = CURRENT_TIMESTAMP,
                board_status = ?,
                consecutive_failures = COALESCE(consecutive_failures, 0) + 1
            WHERE ats = ? AND token = ?
            """,
            (status, ats, token),
        )


async def verify_board(
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    ats: str,
    token: str,
    *,
    live_sync: bool = False,
) -> bool:
    async with sem:
        response_statuses: list[int] = []
        fetch_succeeded = False

        class _ResponseTracker:
            def __init__(self, wrapped: httpx.AsyncClient) -> None:
                self._wrapped = wrapped

            async def get(self, *args: Any, **kwargs: Any) -> httpx.Response:
                response = await self._wrapped.get(*args, **kwargs)
                response_statuses.append(response.status_code)
                return response

        client = _ResponseTracker(client)
        try:
            pretty = token.replace("-", " ").replace("_", " ").title()
            jobs: list[dict] = []

            if ats == "greenhouse":
                base = f"https://boards-api.greenhouse.io/v1/boards/{token}"
                r1, r2 = await asyncio.gather(client.get(base, timeout=15.0), client.get(f"{base}/jobs", timeout=15.0))
                crawl_state["verified_checked"] += 1
                if r1.status_code != 200 or r2.status_code != 200:
                    return False
                name = r1.json().get("name") or pretty
                board = f"https://boards.greenhouse.io/{token}"
                jobs = [
                    {
                        "id": str(j.get("id", i)),
                        "title": (j.get("title") or "").strip(),
                        "location": ((j.get("location") or {}).get("name") or "Unknown").strip(),
                        "url": j.get("absolute_url") or board,
                        "updated_at": j.get("updated_at") or "",
                    }
                    for i, j in enumerate(r2.json().get("jobs") or [])
                ]

            elif ats == "ashby":
                r = await client.get(f"https://api.ashbyhq.com/posting-api/job-board/{token}", timeout=15.0)
                crawl_state["verified_checked"] += 1
                if r.status_code != 200 or r.json().get("jobs") is None:
                    return False
                d = r.json()
                name = d.get("organizationName") or pretty
                board = f"https://jobs.ashbyhq.com/{token}"
                jobs = [
                    {
                        "id": str(j.get("id", i)),
                        "title": (j.get("title") or "").strip(),
                        "location": (j.get("location") or "Unknown").strip(),
                        "url": j.get("jobUrl") or board,
                        "updated_at": j.get("publishedAt") or "",
                    }
                    for i, j in enumerate(d.get("jobs") or [])
                ]

            elif ats == "lever":
                r = await client.get(f"https://api.lever.co/v0/postings/{token}", params={"mode": "json"}, timeout=15.0)
                crawl_state["verified_checked"] += 1
                if r.status_code != 200 or not isinstance(r.json(), list):
                    return False
                name, board = pretty, f"https://jobs.lever.co/{token}"
                for i, j in enumerate(r.json()):
                    ms = j.get("createdAt")
                    ts = datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat() if isinstance(ms, (int, float)) else ""
                    jobs.append({
                        "id": str(j.get("id", i)),
                        "title": (j.get("text") or "").strip(),
                        "location": ((j.get("categories") or {}).get("location") or "Unknown").strip(),
                        "url": j.get("hostedUrl") or board,
                        "updated_at": ts,
                    })

            elif ats == "smartrecruiters":
                r = await client.get(f"https://api.smartrecruiters.com/v1/companies/{token}/postings", params={"limit": 100}, timeout=15.0)
                crawl_state["verified_checked"] += 1
                if r.status_code != 200 or not isinstance(r.json().get("content"), list):
                    return False
                raw = r.json()["content"]
                name = ((raw[0].get("company") or {}).get("name") if raw else None) or token
                board = f"https://jobs.smartrecruiters.com/{token}"
                for i, j in enumerate(raw):
                    lo = j.get("location") or {}
                    jid = str(j.get("id", i))
                    jobs.append({
                        "id": jid,
                        "title": (j.get("name") or "").strip(),
                        "location": lo.get("fullLocation") or _fmt_loc([lo.get("city"), lo.get("region"), lo.get("country")], bool(lo.get("remote"))),
                        "url": f"{board}/{jid}",
                        "updated_at": j.get("releasedDate") or "",
                    })

            elif ats == "workable":
                await asyncio.sleep(1.5)
                r = await client.get(f"https://apply.workable.com/api/v1/widget/accounts/{token}", timeout=15.0)
                crawl_state["verified_checked"] += 1
                if r.status_code != 200 or not isinstance(r.json().get("jobs"), list):
                    return False
                d = r.json()
                name, board = d.get("name") or pretty, f"https://apply.workable.com/{token}"
                seen_codes: set[str] = set()
                for i, j in enumerate(d["jobs"]):
                    code = str(j.get("shortcode") or i)
                    if code in seen_codes:
                        continue
                    seen_codes.add(code)
                    jobs.append({
                        "id": code,
                        "title": (j.get("title") or "").strip(),
                        "location": _fmt_loc([j.get("city"), j.get("state"), j.get("country")], bool(j.get("telecommuting"))),
                        "url": j.get("url") or f"{board}/j/{code}/",
                        "updated_at": j.get("published_on") or "",
                    })

            elif ats == "recruitee":
                r = await client.get(f"https://{token}.recruitee.com/api/offers/", timeout=15.0)
                crawl_state["verified_checked"] += 1
                if r.status_code != 200 or not isinstance(r.json().get("offers"), list):
                    return False
                raw = r.json()["offers"]
                name = (raw[0].get("company_name") if raw else None) or pretty
                board = f"https://{token}.recruitee.com"
                jobs = [
                    {
                        "id": str(j.get("id", i)),
                        "title": (j.get("title") or "").strip(),
                        "location": (j.get("location") or "Unknown").strip(),
                        "url": j.get("careers_url") or board,
                        "updated_at": j.get("created_at") or "",
                    }
                    for i, j in enumerate(raw)
                ]

            elif ats == "pinpoint":
                board = f"https://{token}.pinpointhq.com"
                r = await client.get(f"{board}/postings.json", timeout=15.0)
                crawl_state["verified_checked"] += 1
                if r.status_code != 200:
                    return False
                data = r.json()
                raw = data.get("data") if isinstance(data, dict) else data
                if not isinstance(raw, list):
                    return False
                name = (data.get("company_name") if isinstance(data, dict) else None) or pretty
                for i, j in enumerate(raw):
                    if not isinstance(j, dict):
                        continue
                    jid = str(j.get("id") or i)
                    lo = j.get("location") or {}
                    location_name = lo.get("name") if isinstance(lo, dict) else lo
                    workplace_type = j.get("workplace_type")
                    location = _fmt_loc(
                        [
                            str(location_name) if location_name else None,
                            str(workplace_type) if workplace_type else None,
                        ],
                        default="Unknown",
                    )
                    job_url = j.get("url") or j.get("absolute_url") or f"{board}/postings/{jid}"
                    jobs.append(_make_job(
                        jid,
                        j.get("title"),
                        location,
                        urljoin(f"{board}/", str(job_url)),
                        j.get("updated_at"),
                        j.get("description"),
                    ))

            elif ats == "bamboohr":
                board = f"https://{token}.bamboohr.com"
                r = await client.get(f"{board}/careers/list", timeout=15.0)
                crawl_state["verified_checked"] += 1
                final_url = urlparse(str(r.url))
                if (
                    r.status_code != 200
                    or final_url.hostname in ("bamboohr.com", "www.bamboohr.com")
                    or final_url.path.lower().endswith("/login.php")
                ):
                    return False
                data = r.json()
                raw = data.get("result") if isinstance(data, dict) else None
                if not isinstance(raw, list):
                    return False
                name = (data.get("companyName") if isinstance(data, dict) else None) or pretty
                board = f"{board}/careers"
                for i, j in enumerate(raw):
                    if not isinstance(j, dict):
                        continue
                    jid = str(j.get("id") or i)
                    loc = j.get("location") or {}
                    if not isinstance(loc, dict):
                        loc = {}
                    jobs.append(_make_job(
                        jid,
                        j.get("jobOpeningName"),
                        _fmt_loc(
                            [
                                str(loc.get("city")) if loc.get("city") else None,
                                str(loc.get("state")) if loc.get("state") else None,
                                str(loc.get("country")) if loc.get("country") else None,
                            ],
                            remote=bool(j.get("isRemote")),
                        ),
                        f"{board}/{jid}",
                        j.get("updated_at") or j.get("dateLastModified"),
                        j.get("description"),
                    ))

            elif ats == "breezy":
                board = f"https://{token}.breezy.hr"
                r = await client.get(f"{board}/json", timeout=15.0)
                crawl_state["verified_checked"] += 1
                if r.status_code != 200 or not isinstance(r.json(), list):
                    return False
                raw = r.json()
                name, board = pretty, f"https://{token}.breezy.hr"
                for i, j in enumerate(raw):
                    if not isinstance(j, dict):
                        continue
                    jid = str(j.get("id") or i)
                    loc = j.get("location") or {}
                    if not isinstance(loc, dict):
                        loc = {}
                    location_name = loc.get("name")
                    if loc.get("is_remote"):
                        location = f"{location_name} (Remote)" if location_name else "Remote"
                    else:
                        location = str(location_name or "Unknown")
                    jobs.append(_make_job(
                        jid,
                        j.get("name"),
                        location,
                        str(j.get("url") or f"{board}/jobs/{jid}"),
                        j.get("published_date"),
                        j.get("description"),
                    ))

            elif ats == "teamtailor":
                board = f"https://{token}.teamtailor.com"
                r = await client.get(f"{board}/jobs.rss", timeout=15.0)
                crawl_state["verified_checked"] += 1
                if r.status_code != 200:
                    return False
                root = ET.fromstring(r.text)

                def xml_text(node: ET.Element, tag_name: str) -> str:
                    for child in node.iter():
                        local_name = child.tag.rsplit("}", 1)[-1].split(":")[-1].lower()
                        if local_name == tag_name.lower():
                            return " ".join(
                                part.strip() for part in child.itertext() if part.strip()
                            )
                    return ""

                name = xml_text(root, "title") or pretty
                for i, item in enumerate(
                    node for node in root.iter()
                    if node.tag.rsplit("}", 1)[-1].split(":")[-1].lower() == "item"
                ):
                    guid = xml_text(item, "guid")
                    link = xml_text(item, "link")
                    item_url = link or guid or board
                    location = xml_text(item, "location") or "Remote / Europe"
                    jobs.append(_make_job(
                        guid or link or str(i),
                        xml_text(item, "title"),
                        location,
                        urljoin(f"{board}/", item_url),
                        xml_text(item, "pubDate"),
                        xml_text(item, "description"),
                    ))

            elif ats == "keka":
                board = f"https://{token}.keka.com/careers"
                r = await client.get(board, timeout=15.0)
                crawl_state["verified_checked"] += 1
                if r.status_code != 200 or len(r.text) < 200 or "page not found" in r.text.lower():
                    return False
                name = _html_title(r.text, pretty)
                m_uuid = UUID_RE.search(r.text)
                if m_uuid:
                    jr = await client.get(
                        f"https://{token}.keka.com/careers/api/embedjobs/default/active/{m_uuid.group(0)}",
                        timeout=15.0,
                    )
                    if jr.status_code == 200 and isinstance(jr.json(), list):
                        for i, j in enumerate(jr.json()):
                            jid = str(j.get("id") or j.get("jobId") or i)
                            locs = j.get("jobLocations") or []
                            loc_str = ", ".join(
                                _fmt_loc([l.get("city"), l.get("state"), l.get("countryName") or l.get("name")], default="")
                                for l in locs if isinstance(l, dict)
                            ) or (j.get("location") or "India")
                            jobs.append({
                                "id": jid,
                                "title": (j.get("title") or j.get("jobTitle") or "").strip(),
                                "location": loc_str,
                                "url": f"{board}/jobdetails/{jid}",
                                "updated_at": j.get("publishedDate") or j.get("createdOn") or "",
                            })

            elif ats == "zohorecruit":
                board = f"https://{token}.zohorecruit.in/jobs/Careers"
                r = await client.get(board, timeout=15.0)
                crawl_state["verified_checked"] += 1
                if r.status_code != 200 or "page not found" in r.text.lower():
                    return False
                name = _html_title(r.text, pretty)
                jobs_input = re.search(
                    r"<input\b(?=[^>]*\s+id\s*=\s*(['\"])jobs\1)[^>]*>",
                    r.text,
                    re.I,
                )
                if not jobs_input:
                    return False
                value_match = re.search(
                    r"(?:^|\s)value\s*=\s*(['\"])(.*?)\1",
                    jobs_input.group(0),
                    re.I | re.S,
                )
                if not value_match:
                    return False
                raw_jobs = json.loads(html.unescape(value_match.group(2)))
                if not isinstance(raw_jobs, list):
                    return False
                for j in raw_jobs:
                    if not isinstance(j, dict):
                        continue
                    jid = str(j.get("id") or j.get("Job_Opening_ID") or "")
                    title = str(
                        j.get("Posting_Title")
                        or j.get("Job_Opening_Name")
                        or j.get("title")
                        or ""
                    ).strip()
                    exp_text = str(j.get("Work_Experience") or j.get("experience") or "")
                    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
                    jobs.append({
                        "id": jid,
                        "title": title,
                        "location": _fmt_loc(
                            [
                                j.get("City") or j.get("city"),
                                j.get("State") or j.get("state"),
                                j.get("Country") or j.get("country"),
                            ],
                            remote=bool(j.get("Remote_Job") or j.get("is_remote")),
                            default="India",
                        ),
                        "url": f"{board}/{jid}/{slug}",
                        "updated_at": j.get("Date_Opened") or j.get("updated_at") or "",
                        "desc": exp_text,
                    })

            elif ats == "kula":
                board = f"https://careers.kula.ai/{token}"
                r = await client.get(board, timeout=15.0)
                crawl_state["verified_checked"] += 1
                if r.status_code != 200 or "not found" in r.text.lower()[:800]:
                    return False
                name = _html_title(r.text, pretty)
                seen_ids: set[str] = set()
                pat = rf'href="(/{re.escape(token)}/(\d+)-[^"]+)"[^>]*>([^<]{{3,140}})<'
                for m in re.finditer(pat, r.text):
                    href, jid, title = m.groups()
                    if jid in seen_ids:
                        continue
                    seen_ids.add(jid)
                    jobs.append({
                        "id": jid,
                        "title": html.unescape(title).strip(),
                        "location": "India / Remote",
                        "url": f"https://careers.kula.ai{href}",
                        "updated_at": "",
                    })

            elif ats == "darwinbox":
                board = f"https://{token}.darwinbox.in/ms/candidate/careers"
                r = await client.get(board, timeout=15.0)
                crawl_state["verified_checked"] += 1
                if r.status_code != 200 or len(r.text) < 200 or "404" in r.text[:500].lower():
                    return False
                name = _html_title(r.text, pretty)

            else:
                return False

            _save_company_and_jobs(ats, token, name, board, jobs)
            fetch_succeeded = True
            crawl_state["active_companies"] += 1
            return True
        except Exception:
            crawl_state["verified_checked"] += 1
            return False
        finally:
            _record_company_health(
                ats,
                token,
                success=fetch_succeeded,
                has_jobs=bool(locals().get("jobs")),
                dead_404=any(status in {404, 410} for status in response_statuses),
                live_sync=live_sync,
            )


async def run_pipeline(ats_filter: str, source: str, limit: int, prefixes: str = "a-z", deep: bool = False) -> None:
    expanded_prefixes = _expand_prefixes(prefixes)
    crawl_state.update({
        "running": True,
        "stage": "discovering new boards",
        "operation": "board_discovery",
        "tokens_found": 0,
        "verified_checked": 0,
        "active_companies": 0,
        "companies_synced": 0,
        "companies_failed": 0,
        "skipped_recent": 0,
        "skipped_dead": 0,
        "error": None,
    })
    if ats_filter == "all":
        selected = list(ATS_CONFIG.keys())
    elif ats_filter == "india":
        selected = list(INDIAN_ATS)
    else:
        selected = [ats_filter]

    try:
        async with httpx.AsyncClient(headers={"User-Agent": "Mozilla/5.0 MultiATSFinder/3.0"}, follow_redirects=True) as client:
            cdx_api = None
            if source in ("commoncrawl", "both"):
                coll = await client.get("https://index.commoncrawl.org/collinfo.json", timeout=20.0)
                coll.raise_for_status()
                cdx_api = coll.json()[0]["cdx-api"]

            candidates: set[tuple[str, str]] = set()
            prefix_calls = 0
            for ats in selected:
                if deep:
                    for index, prefix in enumerate(expanded_prefixes, start=1):
                        crawl_state["stage"] = f"discovering {ats} [{prefix}*] ({index}/{len(expanded_prefixes)})"
                        if prefix_calls:
                            await asyncio.sleep(1.0)
                        candidates |= await fetch_cdx(client, ats, limit, source, cdx_api, prefix, deep=True)
                        prefix_calls += 1
                else:
                    crawl_state["stage"] = f"discovering {ats}"
                    candidates |= await fetch_cdx(client, ats, limit, source, cdx_api)

            deduped = {(a, t.lower()): (a, t) for a, t in candidates}
            pairs = sorted(deduped.values())
            crawl_state["tokens_found"] = len(pairs)
            crawl_state["stage"] = "verifying boards"

            default_sem, slow_sem = asyncio.Semaphore(12), asyncio.Semaphore(2)
            await asyncio.gather(*(verify_board(client, slow_sem if a == "workable" else default_sem, a, t) for a, t in pairs))

        crawl_state["stage"] = "done"
    except Exception as exc:
        crawl_state["stage"] = "error"
        crawl_state["error"] = str(exc)
    finally:
        crawl_state["running"] = False


async def run_live_job_sync(
    force: bool = False,
    ats_filter: str = "all",
    limit: int = 20000,
) -> None:
    if crawl_state["running"] and crawl_state["stage"] != "queued":
        return
    selected = (
        list(ATS_CONFIG)
        if ats_filter == "all"
        else list(INDIAN_ATS)
        if ats_filter == "india"
        else [ats_filter]
    )
    placeholders = ", ".join("?" for _ in selected)
    crawl_state.update({
        "running": True,
        "stage": "loading known boards for live sync",
        "operation": "live_job_sync",
        "tokens_found": 0,
        "verified_checked": 0,
        "active_companies": 0,
        "companies_synced": 0,
        "companies_failed": 0,
        "skipped_recent": 0,
        "skipped_dead": 0,
        "error": None,
    })
    try:
        with get_db() as conn:
            rows = conn.execute(
                f"""
                SELECT ats, token,
                    CASE WHEN datetime(COALESCE(last_job_sync_at, '')) >=
                        datetime('now', '-24 hours') THEN 1 ELSE 0 END AS synced_recent,
                    CASE WHEN (
                        LOWER(COALESCE(board_status, 'active')) = 'dead_404'
                        OR COALESCE(consecutive_failures, 0) >= 3
                    ) AND (
                        COALESCE(last_verified_at, '') = ''
                        OR datetime(last_verified_at) >= datetime('now', '-14 days')
                    ) THEN 1 ELSE 0 END AS dead_recent
                FROM companies
                WHERE LOWER(ats) IN ({placeholders})
                ORDER BY LOWER(name), LOWER(ats), LOWER(token)
                """,
                [ats.lower() for ats in selected],
            ).fetchall()

        due: list[sqlite3.Row] = []
        for row in rows:
            if row["dead_recent"]:
                crawl_state["skipped_dead"] += 1
            elif row["synced_recent"] and not force:
                crawl_state["skipped_recent"] += 1
            else:
                due.append(row)
        due = due[:max(1, limit)]
        crawl_state["tokens_found"] = len(rows)
        crawl_state["stage"] = "syncing known ATS boards"

        default_sem = asyncio.Semaphore(12)
        slow_sem = asyncio.Semaphore(2)
        if due:
            async with httpx.AsyncClient(
                headers={"User-Agent": "Mozilla/5.0 MultiATSFinder/3.0"},
                follow_redirects=True,
                timeout=20.0,
            ) as http_client:
                results = await asyncio.gather(
                    *(
                        verify_board(
                            http_client,
                            slow_sem if row["ats"].lower() == "workable" else default_sem,
                            row["ats"].lower(),
                            row["token"],
                            live_sync=True,
                        )
                        for row in due
                    ),
                    return_exceptions=True,
                )
        else:
            results = []
        for result in results:
            if isinstance(result, BaseException):
                crawl_state["companies_failed"] += 1
                _logger.error("Live ATS board sync failed: %s", result)
            elif result:
                crawl_state["companies_synced"] += 1
            else:
                crawl_state["companies_failed"] += 1
        crawl_state["stage"] = "done"
    except Exception as exc:
        crawl_state["stage"] = "error"
        crawl_state["error"] = str(exc)
    finally:
        crawl_state["running"] = False


@app.get("/")
def serve_ui():
    return FileResponse(BASE_DIR / "index.html")


@app.post("/api/sync")
async def start_live_job_sync(
    background_tasks: BackgroundTasks,
    ats: str = Query(
        "all",
        pattern="^(all|india|greenhouse|ashby|lever|smartrecruiters|workable|recruitee|pinpoint|bamboohr|breezy|teamtailor|keka|zohorecruit|kula|darwinbox)$",
    ),
    limit: int = Query(3000, ge=1, le=20000),
    force: bool = Query(False),
) -> dict[str, Any]:
    if crawl_state["running"]:
        return {"status": "already_running", "state": crawl_state}
    crawl_state.update({
        "running": True,
        "stage": "queued for live job sync",
        "error": None,
    })
    background_tasks.add_task(run_live_job_sync, force, ats, limit)
    return {"status": "started"}


@app.post("/api/discover")
async def start_discovery(
    background_tasks: BackgroundTasks,
    ats: str = Query("india", pattern="^(all|india|greenhouse|ashby|lever|smartrecruiters|workable|recruitee|pinpoint|bamboohr|breezy|teamtailor|keka|zohorecruit|kula|darwinbox)$"),
    source: str = Query("both", pattern="^(commoncrawl|wayback|both)$"),
    limit: int = Query(3000, ge=100, le=20000),
    prefixes: str = Query("a-z", min_length=1, max_length=100),
    deep: bool = Query(False),
):
    if crawl_state["running"]:
        return {"status": "already_running", "state": crawl_state}
    try:
        _expand_prefixes(prefixes)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    background_tasks.add_task(run_pipeline, ats, source, limit, prefixes, deep)
    return {"status": "started"}


@app.get("/api/status")
def get_status():
    with get_db() as conn:
        c = conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0]
        j = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        by_ats = {r["ats"]: r["cnt"] for r in conn.execute("SELECT ats, COUNT(*) AS cnt FROM companies GROUP BY ats").fetchall()}
        last_sync = conn.execute(
            "SELECT MAX(updated_at) FROM ("
            "SELECT updated_at FROM companies UNION ALL SELECT updated_at FROM jobs"
            ")"
        ).fetchone()[0]
    return {
        **crawl_state,
        "db_companies": c,
        "db_jobs": j,
        "by_ats": by_ats,
        "last_sync": last_sync,
    }


def _parse_multi(val: str) -> list[str]:
    values = []
    seen = set()
    for item in str(val or "").split(","):
        value = item.strip()
        if value and value.lower() != "all" and value.lower() not in seen:
            values.append(value)
            seen.add(value.lower())
    return values


def _ats_clause(ats: str, col: str = "ats") -> tuple[str, list[str]]:
    selected = _parse_multi(ats)
    if not selected:
        return "", []
    values = []
    for value in selected:
        if value.lower() == "india":
            values.extend(INDIAN_ATS)
        else:
            values.append(value.lower())
    values = list(dict.fromkeys(values))
    placeholders = ", ".join("?" for _ in values)
    return f" AND LOWER({col}) IN ({placeholders})", values


@app.get("/api/companies")
def list_companies(ats: str = "all", q: str = "", min_jobs: int = 0, limit: int = Query(300, ge=1, le=3000)):
    clause, extra = _ats_clause(ats)
    sql = f"SELECT ats, token, name, board_url, career_url, job_count, updated_at FROM companies WHERE (name LIKE ? OR token LIKE ?) AND job_count >= ? {clause} ORDER BY job_count DESC, name ASC LIMIT ?"
    with get_db() as conn:
        rows = conn.execute(sql, [f"%{q}%", f"%{q}%", min_jobs, *extra, limit]).fetchall()
    return [dict(r) for r in rows]


ROLE_PRESETS = {
    "genai_agentic": (
        "genai", "gen ai", "generative ai", "agentic", "ai agent", "agent engineer",
        " llm ", " llms ", "large language model", " rag ", "prompt engineer",
        "applied ai", "conversational ai", "voice ai", "multimodal", "foundation model",
        "langchain", "langgraph", " mcp ", "copilot", "ai engineer", "ai developer",
        "ai platform", "ai systems", "ai architect",
    ),
    "ml_nlp": (
        "machine learning", " ml ", " mle ", " ai ml ", " ml ai ",
        " nlp ", "natural language", "deep learning", "computer vision",
        "artificial intelligence", "applied scientist", "research scientist",
        "research engineer", "mlops", "ml ops", "speech", " asr ", " tts ",
        "recommendation", "reinforcement learning",
    ),
    "fde": (
        "forward deployed", " fde ", "deployment engineer", "deployed engineer",
        "solutions engineer", "solution engineer", "solutions architect",
        "field engineer", "customer engineer", "implementation engineer",
        "technical solutions", "ai solutions", "delivery engineer",
    ),
    "data": ("data scientist", "data analyst", "data engineer", "analytics"),
    "intern": (" intern ", "internship", "trainee", "apprentice", "fresher", "new grad", "graduate"),
}

NON_ENG_EXCLUDE = (
    " sales ", "account executive", "business development", " bdr ", " sdr ",
    "recruiter", "recruiting", "talent acquisition", "marketing", "copywriter",
    "content writer", "annotator", "labeler", "data entry", "legal", "counsel",
    "customer support", "hr ", "human resources", "payroll",
)

REMOTE_INDIA_TERMS = (
    "india", "bengaluru", "bangalore", "pune", "hyderabad", "mumbai",
    "delhi", "gurugram", "noida", "chennai", "ist",
)
REMOTE_US_TERMS = (
    "united states", "usa", "us", "dc", "nyc", "california", "new york",
    "texas", "americas", "north america", "canada",
)
REMOTE_EU_TERMS = (
    "uk", "united kingdom", "london", "europe", "emea", "poland", "spain",
    "germany", "france", "ireland", "netherlands",
)
REMOTE_GLOBAL_TERMS = ("global", "anywhere", "worldwide")
REMOTE_GLOBAL_EXCLUDES = tuple(
    dict.fromkeys((*REMOTE_US_TERMS, *REMOTE_EU_TERMS, *REMOTE_INDIA_TERMS))
)
REMOTE_FLEXIBLE_TERMS = ("flexible", "hybrid", "or")

EXP_PATTERNS: dict[str, re.Pattern] = {
    "0-1": re.compile(r"\b0\s*[-–]\s*1\b|\b0\b.*\byear|\bfresher\b|\bentry.?level\b|\bintern\b", re.I),
    "1-2": re.compile(r"\b1\s*[-–]\s*2\b|\b1\s*[-–]\s*3\b|\b1\b.*\byear", re.I),
    "2-3": re.compile(r"\b2\s*[-–]\s*3\b|\b2\s*[-–]\s*4\b|\b2\b.*\byear|\b3\b.*\byear", re.I),
    "3+":  re.compile(r"\b[3-9]\s*[-–]\s*\d+\b|\b[3-9]\+?\s*year|\b1[0-9]\b.*\byear|\bsenior\b|\bstaff\b|\bprincipal\b|\blead\b|\bmanager\b", re.I),
}
_EXPERIENCE_RANGE_RE = re.compile(
    r"\b(?P<minimum>\d+(?:\.\d+)?)\s*(?:-|–|—|to)\s*"
    r"(?P<maximum>\d+(?:\.\d+)?)\s*\+?\s*(?:years?|yrs?)\b",
    re.I,
)
_EXPERIENCE_UNDER_RE = re.compile(
    r"(?:<|under|less than|up to)\s*(\d+(?:\.\d+)?)\s*(?:years?|yrs?)\b",
    re.I,
)
_EXPERIENCE_OVER_RE = re.compile(
    r"(?:>|over|more than|at least|minimum of)\s*"
    r"(\d+(?:\.\d+)?)\s*(?:years?|yrs?)\b",
    re.I,
)
_EXPERIENCE_PLUS_RE = re.compile(r"\b(\d+(?:\.\d+)?)\s*\+\s*(?:years?|yrs?)\b", re.I)
_EXPERIENCE_SINGLE_RE = re.compile(r"\b(\d+(?:\.\d+)?)\s*(?:years?|yrs?)\b", re.I)


def _job_filters_sql(
    role: str,
    location: str = "",
    remote_type: str = "all",
    exclude_loc: str = "",
    p: str = "",
    applied_status: str = "all",
    exp: str = "all",
    freshness: str = "all",
) -> tuple[str, list[str]]:
    normalized_title = (
        f"LOWER(' ' || REPLACE(REPLACE(REPLACE(REPLACE(REPLACE("
        f"{p}title, '/', ' '), '-', ' '), '(', ' '), ')', ' '), ',', ' ') || ' ')"
    )
    norm_loc = (
        f"(' ' || LOWER(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE("
        f"{p}location, '/', ' '), '-', ' '), '(', ' '), ')', ' '), ',', ' ')) || ' ')"
    )
    clauses: list[str] = []
    params: list[str] = []

    role_filters = []
    should_exclude_non_engineering = False
    selected_roles = [value.lower() for value in _parse_multi(role)]
    if "all_roles" not in selected_roles and "all" not in selected_roles:
        for selected_role in selected_roles:
            keywords = ROLE_PRESETS.get(selected_role)
            if selected_role == "target_all":
                keywords = (
                    ROLE_PRESETS["genai_agentic"]
                    + ROLE_PRESETS["ml_nlp"]
                    + ROLE_PRESETS["fde"]
                )
            if not keywords:
                role_filters.append("0")
                continue
            role_clauses = [f"{normalized_title} LIKE ?" for _ in keywords]
            role_params = [f"%{keyword.lower()}%" for keyword in keywords]
            if selected_role in ("target_all", "ml_nlp"):
                role_clauses.append(
                    f"({normalized_title} LIKE ? AND {normalized_title} LIKE ?)"
                )
                role_params.extend(("% ai %", "% software engineer %"))
            role_filters.append("(" + " OR ".join(role_clauses) + ")")
            params.extend(role_params)
            if selected_role in ("target_all", "genai_agentic", "ml_nlp", "fde"):
                should_exclude_non_engineering = True
    if role_filters:
        clauses.append("(" + " OR ".join(role_filters) + ")")
    if should_exclude_non_engineering:
        exclude_clauses = [f"{normalized_title} LIKE ?" for _ in NON_ENG_EXCLUDE]
        clauses.append(f"NOT ({' OR '.join(exclude_clauses)})")
        params.extend(f"%{keyword.lower()}%" for keyword in NON_ENG_EXCLUDE)

    if location.strip():
        if location.strip().lower() == "india":
            clauses.append(f"{norm_loc} LIKE ?")
            params.append("% india %")
        else:
            clauses.append(f"LOWER({p}location) LIKE ?")
            params.append(f"%{location.strip().lower()}%")

    remote_expr = f"{norm_loc} LIKE '% remote %'"

    def matching_terms(terms: tuple[str, ...]) -> tuple[str, list[str]]:
        return (
            "(" + " OR ".join(f"{norm_loc} LIKE ?" for _ in terms) + ")",
            [f"% {term} %" for term in terms],
        )

    def remote_condition(selected_type: str) -> tuple[str, list[str]]:
        if selected_type == "remote_any":
            return remote_expr, []
        if selected_type == "remote_india":
            terms_sql, terms_params = matching_terms(REMOTE_INDIA_TERMS)
            return f"({remote_expr} AND {terms_sql})", terms_params
        if selected_type == "remote_global":
            global_sql, global_params = matching_terms(REMOTE_GLOBAL_TERMS)
            exclude_sql, exclude_params = matching_terms(REMOTE_GLOBAL_EXCLUDES)
            return (
                f"({remote_expr} AND ({norm_loc} = ' remote ' OR {global_sql}) "
                f"AND NOT {exclude_sql})",
                [*global_params, *exclude_params],
            )
        remote_terms = {
            "remote_us": REMOTE_US_TERMS,
            "remote_eu": REMOTE_EU_TERMS,
            "remote_flexible": REMOTE_FLEXIBLE_TERMS,
        }.get(selected_type)
        if remote_terms:
            terms_sql, terms_params = matching_terms(remote_terms)
            return f"({remote_expr} AND {terms_sql})", terms_params
        if selected_type.startswith("custom:"):
            custom_location = unquote(selected_type[len("custom:"):]).strip().lower()
            return (
                (f"LOWER({p}location) LIKE ?", [f"%{custom_location}%"])
                if custom_location
                else ("0", [])
            )
        return "0", []

    remote_filters = [
        remote_condition(value.lower()) for value in _parse_multi(remote_type)
    ]
    if remote_filters:
        clauses.append("(" + " OR ".join(sql for sql, _ in remote_filters) + ")")
        for _, remote_params in remote_filters:
            params.extend(remote_params)

    selected_experience = [value.lower() for value in _parse_multi(exp)]
    if selected_experience:
        bucket_expression = (
            f"EXPERIENCE_BUCKET(COALESCE({p}title, ''), "
            f"COALESCE({p}description, ''), {p}exp_min, {p}exp_max, "
            f"COALESCE({p}exp_label, ''))"
        )
        band_expression = (
            f"EXPERIENCE_BAND(COALESCE({p}title, ''), "
            f"COALESCE({p}description, ''), {p}exp_min, {p}exp_max)"
        )
        selected_conditions = []
        for value in selected_experience:
            if value in EXP_PATTERNS or value == "unspecified":
                selected_conditions.append((f"{bucket_expression} = ?", [value]))
            elif value in ("under5", "over5"):
                selected_conditions.append((f"{band_expression} = ?", [value]))
            else:
                selected_conditions.append(("0", []))
        clauses.append("(" + " OR ".join(sql for sql, _ in selected_conditions) + ")")
        for _, experience_params in selected_conditions:
            params.extend(experience_params)

    excluded_locations = []
    for term in exclude_loc.split(","):
        normalized_term = " ".join(re.sub(r"[/\-(),]+", " ", term.lower()).split())
        if normalized_term:
            excluded_locations.append(normalized_term)
    if excluded_locations:
        clauses.append(
            "NOT (" + " OR ".join(f"{norm_loc} LIKE ?" for _ in excluded_locations) + ")"
        )
        params.extend(f"% {term} %" for term in excluded_locations)

    selected_statuses = [
        value.lower()
        for value in _parse_multi(applied_status)
        if value.lower() in ("applied", "not_applied")
    ]
    if selected_statuses:
        placeholders = ", ".join("?" for _ in selected_statuses)
        clauses.append(
            f"COALESCE({p}applied_status, 'not_applied') IN ({placeholders})"
        )
        params.extend(selected_statuses)
    elif _parse_multi(applied_status):
        clauses.append("0")

    freshness_offsets = {"24h": "-1 day", "3d": "-3 days", "7d": "-7 days"}
    selected_freshness = freshness.strip().lower()
    if selected_freshness in freshness_offsets:
        clauses.append(
            f"{p}first_seen_at >= datetime('now', '{freshness_offsets[selected_freshness]}')"
        )
    elif selected_freshness != "all":
        clauses.append("0")

    return (" AND " + " AND ".join(clauses), params) if clauses else ("", [])


def _remote_location_bucket(location: str) -> str | None:
    normalized = " " + " ".join(
        re.sub(r"[/\-(),]+", " ", location.lower()).split()
    ) + " "
    if " remote " not in normalized:
        return None

    def has_term(terms: tuple[str, ...]) -> bool:
        return any(f" {term} " in normalized for term in terms)

    if has_term(REMOTE_FLEXIBLE_TERMS):
        return "flexible"
    if has_term(REMOTE_INDIA_TERMS):
        return "india"
    if has_term(REMOTE_US_TERMS):
        return "us"
    if has_term(REMOTE_EU_TERMS):
        return "eu"
    if (
        normalized == " remote "
        or has_term(REMOTE_GLOBAL_TERMS)
    ) and not has_term(REMOTE_GLOBAL_EXCLUDES):
        return "global"
    return None


def _experience_band(
    title: str,
    desc: str = "",
    exp_min: int | float | None = None,
    exp_max: int | float | None = None,
) -> str | None:
    text = re.sub(r"<[^>]*>", " ", f"{title} {desc}")
    text = html.unescape(text)

    match = _EXPERIENCE_RANGE_RE.search(text)
    if match:
        minimum, maximum = float(match["minimum"]), float(match["maximum"])
        if maximum < 5:
            return "under5"
        if minimum >= 5:
            return "over5"
        return "boundary"

    match = _EXPERIENCE_UNDER_RE.search(text)
    if match:
        return "under5" if float(match[1]) <= 5 else "boundary"

    match = _EXPERIENCE_OVER_RE.search(text)
    if match:
        return "over5" if float(match[1]) >= 5 else "boundary"

    match = _EXPERIENCE_PLUS_RE.search(text)
    if match:
        return "over5" if float(match[1]) >= 5 else "boundary"

    match = _EXPERIENCE_SINGLE_RE.search(text)
    if match:
        years = float(match[1])
        if years < 5:
            return "under5"
        if years > 5:
            return "over5"
        return "boundary"

    if exp_min is not None or exp_max is not None:
        try:
            minimum = float(exp_min) if exp_min is not None else None
        except (TypeError, ValueError):
            minimum = None
        try:
            maximum = float(exp_max) if exp_max is not None else None
        except (TypeError, ValueError):
            maximum = None
        if minimum is None and maximum is None:
            return None
        if maximum is not None and maximum < 5:
            return "under5"
        if minimum is not None and minimum >= 5:
            return "over5"
        return "boundary"
    return None


def _experience_bucket(
    title: str,
    desc: str = "",
    exp_min: int | float | None = None,
    exp_max: int | float | None = None,
    stored_label: str = "",
) -> str:
    text = html.unescape(re.sub(r"<[^>]*>", " ", f"{title} {desc}"))
    stored = str(stored_label or "").strip().lower()
    bucket = next(
        (name for name in EXP_PATTERNS if stored.startswith(name)),
        None,
    )
    if bucket is None and (exp_min is not None or exp_max is not None):
        try:
            minimum = float(exp_min) if exp_min is not None else None
        except (TypeError, ValueError):
            minimum = None
        try:
            maximum = float(exp_max) if exp_max is not None else None
        except (TypeError, ValueError):
            maximum = None
        if maximum is not None and maximum <= 1:
            bucket = "0-1"
        elif minimum is not None and minimum >= 3:
            bucket = "3+"
        elif minimum is not None and minimum >= 2:
            bucket = "2-3"
        elif minimum is not None or maximum is not None:
            bucket = "1-2"
    if bucket is None:
        bucket = next(
            (name for name, pattern in EXP_PATTERNS.items() if pattern.search(text)),
            None,
        )
    return bucket or "unspecified"


def _matches_exp(
    title: str,
    exp: str,
    desc: str = "",
    exp_min: int | float | None = None,
    exp_max: int | float | None = None,
    stored_label: str = "",
) -> bool:
    selected = [value.lower() for value in _parse_multi(exp)]
    if not selected:
        return True
    band = _experience_band(title, desc, exp_min, exp_max)
    if "under5" in selected and band == "under5":
        return True
    if "over5" in selected and band == "over5":
        return True
    bucket = _experience_bucket(title, desc, exp_min, exp_max, stored_label)
    return bucket in selected


def _exp_label(
    title: str,
    desc: str = "",
    exp_min: int | float | None = None,
    exp_max: int | float | None = None,
    stored_label: str = "",
) -> str:
    band = _experience_band(title, desc, exp_min, exp_max)
    if band == "under5":
        return "< 5 years"
    if band == "over5":
        return "> 5 years"
    if band == "boundary":
        label = str(stored_label or "").strip()
        return label if label and label.lower() != "unspecified" else "Around 5 years"
    return "Unspecified"


@app.get("/api/jobs")
def search_jobs(
    ats: str = "all",
    q: str = "",
    location: str = "",
    role: str = "all",
    exp: str = "all",
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    page: int | None = Query(None, ge=1),
    remote_type: str = "all",
    exclude_loc: str = "",
    applied_status: str = "all",
    freshness: str = Query("all", pattern="^(all|24h|3d|7d)$"),
):
    if page is not None and offset == 0:
        offset = (page - 1) * limit
    clause, extra = _ats_clause(ats)
    job_filter_sql, job_filter_params = _job_filters_sql(
        role,
        location,
        remote_type,
        exclude_loc,
        applied_status=applied_status,
        exp=exp,
        freshness=freshness,
    )
    filtered_sql = (
        "SELECT id, ats, company_name, title, location, absolute_url, updated_at, "
        "description, exp_min, exp_max, exp_label, first_seen_at, "
        "COALESCE(applied_status, 'not_applied') AS applied_status "
        f"FROM jobs WHERE title LIKE ? {clause}{job_filter_sql}"
    )
    query_params = [f"%{q}%", *extra, *job_filter_params]
    with get_db() as conn:
        total = conn.execute(
            f"SELECT COUNT(*) FROM ({filtered_sql}) AS filtered_jobs",
            query_params,
        ).fetchone()[0]
        rows = conn.execute(
            f"SELECT * FROM ({filtered_sql}) AS filtered_jobs "
            "ORDER BY updated_at DESC, first_seen_at DESC, id DESC LIMIT ? OFFSET ?",
            [*query_params, limit, offset],
        ).fetchall()
    results = []
    for r in rows:
        d = dict(r)
        description = d.pop("description", "")
        exp_min = d.pop("exp_min", None)
        exp_max = d.pop("exp_max", None)
        stored_exp_label = d.pop("exp_label", "")
        d["exp_label"] = _exp_label(
            d["title"], description, exp_min, exp_max, stored_exp_label
        )
        results.append(d)
    return {
        "jobs": results,
        "total": total,
        "limit": limit,
        "offset": offset,
        "page": (offset // limit) + 1,
    }


@app.post("/api/jobs/status")
def update_job_status(payload: dict[str, object]):
    job_id = payload.get("id")
    status = payload.get("status")
    if not isinstance(job_id, str) or not job_id.strip():
        raise HTTPException(status_code=422, detail="A job id is required")
    if not isinstance(status, str) or status not in ("applied", "not_applied"):
        raise HTTPException(
            status_code=422,
            detail="Status must be 'applied' or 'not_applied'",
        )
    with get_db() as conn:
        cursor = conn.execute(
            "UPDATE jobs SET applied_status = ? WHERE id = ?",
            (status, job_id),
        )
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail="Job not found")
    return {"ok": True, "id": job_id, "status": status}


@app.get("/api/remote-types")
def list_remote_types() -> list[dict[str, str]]:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT location, COUNT(*) AS cnt FROM jobs "
            "WHERE LOWER(location) LIKE '%remote%' "
            "GROUP BY location ORDER BY cnt DESC"
        ).fetchall()
    return [
        {
            "value": f"custom:{row['location']}",
            "label": f"Remote: {row['location']} ({row['cnt']})",
        }
        for row in rows
        if _remote_location_bucket(row["location"]) is None
    ][:30]


def _style_sheet(ws, headers: list[str], widths: list[int]) -> None:
    fill, font = PatternFill("solid", fgColor="1F2937"), Font(bold=True, color="FFFFFF", size=11)
    ws.append(headers)
    for idx, w in enumerate(widths, start=1):
        cell = ws.cell(row=1, column=idx)
        cell.fill, cell.font, cell.alignment = fill, font, Alignment(vertical="center")
        ws.column_dimensions[get_column_letter(idx)].width = w
    ws.row_dimensions[1].height = 24
    ws.freeze_panes = "A2"


@app.get("/api/export/companies.xlsx")
def export_xlsx(
    ats: str = "all",
    q: str = "",
    min_jobs: int = 0,
    include_jobs: bool = True,
    job_q: str = "",
    location: str = "",
    role: str = "all",
    exp: str = "all",
    remote_type: str = "all",
    exclude_loc: str = "",
    applied_status: str = "all",
    freshness: str = Query("all", pattern="^(all|24h|3d|7d)$"),
):
    c_clause, c_extra = _ats_clause(ats, "ats")
    j_clause, j_extra = _ats_clause(ats, "j.ats")
    remote_filter_sql, remote_filter_params = _job_filters_sql(
        role,
        location=location,
        remote_type=remote_type,
        exclude_loc=exclude_loc,
        p="j.",
        applied_status=applied_status,
        exp=exp,
        freshness=freshness,
    )
    with get_db() as conn:
        companies = conn.execute(
            f"SELECT ats, name, token, job_count, board_url, career_url, updated_at FROM companies WHERE (name LIKE ? OR token LIKE ?) AND job_count >= ? {c_clause} ORDER BY job_count DESC, name ASC",
            [f"%{q}%", f"%{q}%", min_jobs, *c_extra],
        ).fetchall()
        jobs = conn.execute(
            f"SELECT j.ats, j.company_name, j.title, j.location, j.absolute_url, j.updated_at, COALESCE(j.applied_status, 'not_applied') AS applied_status FROM jobs j JOIN companies c ON j.ats = c.ats AND j.company_token = c.token WHERE (c.name LIKE ? OR c.token LIKE ?) AND c.job_count >= ? {j_clause}{remote_filter_sql} AND j.title LIKE ? ORDER BY j.company_name ASC, j.updated_at DESC",
            [
                f"%{q}%",
                f"%{q}%",
                min_jobs,
                *j_extra,
                *remote_filter_params,
                f"%{job_q}%",
            ],
        ).fetchall() if include_jobs else []

    wb = Workbook()
    zebra, link = PatternFill("solid", fgColor="F9FAFB"), Font(color="2563EB", underline="single")

    ws1 = wb.active
    ws1.title = "Companies"
    _style_sheet(ws1, ["ATS", "Company Name", "Board Token", "Open Jobs", "Careers Page", "Direct Careers", "Updated (UTC)"], [15, 30, 24, 12, 46, 46, 26])
    for i, c in enumerate(companies, start=2):
        ws1.append([c["ats"].title(), c["name"], c["token"], c["job_count"], c["board_url"], c["career_url"] or "", c["updated_at"]])
        ws1.cell(row=i, column=5).hyperlink = c["board_url"]
        ws1.cell(row=i, column=5).font = link
        if c["career_url"]:
            ws1.cell(row=i, column=6).hyperlink = c["career_url"]
            ws1.cell(row=i, column=6).font = link
        if i % 2 == 0:
            for col in range(1, 8):
                ws1.cell(row=i, column=col).fill = zebra
    ws1.auto_filter.ref = ws1.dimensions

    if include_jobs:
        ws2 = wb.create_sheet("Live Jobs")
        _style_sheet(ws2, ["ATS", "Company", "Role Title", "Location", "Apply Link", "Updated At", "Applied Status"], [15, 28, 42, 28, 48, 26, 18])
        for i, j in enumerate(jobs, start=2):
            ws2.append([j["ats"].title(), j["company_name"], j["title"], j["location"], j["absolute_url"], j["updated_at"], j["applied_status"]])
            ws2.cell(row=i, column=5).hyperlink = j["absolute_url"]
            ws2.cell(row=i, column=5).font = link
            if i % 2 == 0:
                for col in range(1, 8):
                    ws2.cell(row=i, column=col).fill = zebra
        ws2.auto_filter.ref = ws2.dimensions

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    fname = f"ats_companies_{ats}_{datetime.now(timezone.utc).strftime('%Y%m%d')}.xlsx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=int(os.getenv("PORT", "8000")))