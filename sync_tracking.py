from __future__ import annotations

import sqlite3
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent / "ats_finder.db"


def due_sources(
    group: str,
    sources: list[str],
    *,
    force: bool,
) -> tuple[list[str], list[str]]:
    with sqlite3.connect(DB_PATH, timeout=30.0) as conn:
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS app_settings "
            "(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        due: list[str] = []
        skipped: list[str] = []
        for source in sources:
            key = f"last_sync_at:{group}:{source}"
            row = conn.execute(
                "SELECT value FROM app_settings WHERE key = ?", (key,)
            ).fetchone()
            recent = bool(
                row
                and conn.execute(
                    "SELECT datetime(?) >= datetime('now', '-24 hours')",
                    (row[0],),
                ).fetchone()[0]
            )
            (skipped if recent and not force else due).append(source)
        return due, skipped


def mark_sources_synced(group: str, sources: list[str]) -> None:
    if not sources:
        return
    with sqlite3.connect(DB_PATH, timeout=30.0) as conn:
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS app_settings "
            "(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        conn.executemany(
            """
            INSERT INTO app_settings (key, value)
            VALUES (?, CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE SET value = CURRENT_TIMESTAMP
            """,
            [(f"last_sync_at:{group}:{source}",) for source in sources],
        )
