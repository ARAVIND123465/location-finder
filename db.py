"""
SQLite persistence for the restartable location pipeline.
Every row is stored with status:
  pending | processing | done | not_found | needs_review | error
"""

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from config import DB_PATH

OUTPUT_COLUMNS = [
    "company_name",
    "address",
    "city",
    "state",
    "country",
    "pincode",
    "multiple_locations",
    "source",
    "source_url",
    "evidence",
    "confidence",
    "status",
    "error",
    "needs_review",
    "attempts",
    "enriched_at",
    "search_queries",
    "source_links",
    "stage0_status",
    "stage0_reason",
    "final_url",
    "http_code",
]


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


class LocationDB:
    def __init__(self, db_path: Path = DB_PATH):
        self.db_path = Path(db_path)
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS companies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                input_name TEXT,
                website TEXT UNIQUE NOT NULL,
                linkedin_url TEXT,
                company_name TEXT,
                address TEXT,
                city TEXT,
                state TEXT,
                country TEXT,
                pincode TEXT,
                multiple_locations INTEGER DEFAULT 0,
                source TEXT DEFAULT '',
                source_url TEXT DEFAULT '',
                evidence TEXT DEFAULT '',
                confidence TEXT DEFAULT '',
                status TEXT DEFAULT 'pending',
                error TEXT DEFAULT '',
                needs_review INTEGER DEFAULT 0,
                attempts INTEGER DEFAULT 0,
                enriched_at TEXT DEFAULT '',
                search_queries TEXT DEFAULT '',
                source_links TEXT DEFAULT '',
                stage0_status TEXT DEFAULT '',
                stage0_reason TEXT DEFAULT '',
                final_url TEXT DEFAULT '',
                http_code INTEGER DEFAULT 0
            )
            """
        )
        # Migrate existing DBs if columns are missing
        for col, col_def in (
            ("search_queries", "TEXT DEFAULT ''"),
            ("source_links", "TEXT DEFAULT ''"),
            ("stage0_status", "TEXT DEFAULT ''"),
            ("stage0_reason", "TEXT DEFAULT ''"),
            ("final_url", "TEXT DEFAULT ''"),
            ("http_code", "INTEGER DEFAULT 0"),
        ):
            try:
                self.conn.execute(f"ALTER TABLE companies ADD COLUMN {col} {col_def}")
            except sqlite3.OperationalError:
                pass
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS homepage_cache (
                domain TEXT PRIMARY KEY,
                final_url TEXT NOT NULL,
                html TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS domain_cache (
                domain TEXT PRIMARY KEY,
                result_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def get_cached_domain(self, domain: str) -> Optional[dict[str, Any]]:
        import json
        cur = self.conn.execute(
            "SELECT result_json FROM domain_cache WHERE domain = ?", (domain,)
        )
        row = cur.fetchone()
        if not row:
            return None
        try:
            return json.loads(row["result_json"])
        except Exception:
            return None

    def set_cached_domain(self, domain: str, data: dict[str, Any]) -> None:
        import json
        if data.get("status") in ("pending", "error"):
            return
        self.conn.execute(
            """
            INSERT OR REPLACE INTO domain_cache (domain, result_json, updated_at)
            VALUES (?, ?, ?)
            """,
            (domain, json.dumps(data, ensure_ascii=False), _utc_now()),
        )
        self.conn.commit()

    def upsert_input_rows(self, rows: list[dict[str, str]]) -> int:
        """
        Insert new websites as 'pending'. Existing websites are kept as-is
        so a restartable job never overwrites completed progress.
        """
        inserted = 0
        for r in rows:
            website = (r.get("website") or "").strip()
            if not website:
                continue
            cur = self.conn.execute(
                """
                INSERT OR IGNORE INTO companies (input_name, website, linkedin_url, status)
                VALUES (?, ?, ?, 'pending')
                """,
                (r.get("input_name", ""), website, r.get("linkedin_url", "")),
            )
            inserted += cur.rowcount
        self.conn.commit()
        return inserted

    def get_homepage_cache(self, domain: str) -> Optional[tuple[str, str]]:
        cur = self.conn.execute(
            "SELECT final_url, html FROM homepage_cache WHERE domain = ?", (domain,)
        )
        row = cur.fetchone()
        if not row:
            return None
        return (row["final_url"], row["html"])

    def set_homepage_cache(self, domain: str, final_url: str, html: str) -> None:
        if not html:
            return
        self.conn.execute(
            """
            INSERT OR REPLACE INTO homepage_cache (domain, final_url, html, updated_at)
            VALUES (?, ?, ?, ?)
            """,
            (domain, final_url, html, _utc_now()),
        )
        self.conn.commit()

    def save_stage0_result(
        self,
        row_id: int,
        stage0_status: str,
        stage0_reason: str,
        final_url: str,
        http_code: int,
        final_row_status: Optional[str] = None,
    ) -> None:
        """Save Stage 0 result immediately; mark website_down/parked as final statuses."""
        if final_row_status:
            self.conn.execute(
                """
                UPDATE companies SET
                    stage0_status = ?,
                    stage0_reason = ?,
                    final_url = ?,
                    http_code = ?,
                    status = ?,
                    error = ?,
                    needs_review = 0,
                    enriched_at = ?
                WHERE id = ?
                """,
                (stage0_status, stage0_reason, final_url, http_code, final_row_status, stage0_reason, _utc_now(), row_id),
            )
        else:
            self.conn.execute(
                """
                UPDATE companies SET
                    stage0_status = ?,
                    stage0_reason = ?,
                    final_url = ?,
                    http_code = ?,
                    status = 'locating'
                WHERE id = ?
                """,
                (stage0_status, stage0_reason, final_url, http_code, row_id),
            )
        self.conn.commit()

    def get_resumable_rows(self) -> list[dict[str, Any]]:
        """Return rows without a final status (resumable across restarts)."""
        cur = self.conn.execute(
            """
            SELECT * FROM companies
            WHERE status IN ('pending', 'processing', 'checking', 'locating', 'error')
            ORDER BY id ASC
            """
        )
        return [dict(row) for row in cur.fetchall()]

    def mark_processing(self, row_id: int) -> None:
        self.conn.execute(
            "UPDATE companies SET status = 'processing' WHERE id = ?",
            (row_id,),
        )
        self.conn.commit()

    def save_result(self, row_id: int, data: dict[str, Any], increment_attempt: bool = True) -> None:
        """Save a row's result immediately to SQLite."""
        attempts_sql = "attempts + 1" if increment_attempt else "attempts"
        self.conn.execute(
            f"""
            UPDATE companies SET
                company_name = ?,
                address = ?,
                city = ?,
                state = ?,
                country = ?,
                pincode = ?,
                multiple_locations = ?,
                source = ?,
                source_url = ?,
                evidence = ?,
                confidence = ?,
                status = ?,
                error = ?,
                needs_review = ?,
                attempts = {attempts_sql},
                enriched_at = ?,
                search_queries = ?,
                source_links = ?,
                stage0_status = COALESCE(NULLIF(?, ''), stage0_status),
                stage0_reason = COALESCE(NULLIF(?, ''), stage0_reason),
                final_url = COALESCE(NULLIF(?, ''), final_url),
                http_code = CASE WHEN ? > 0 THEN ? ELSE http_code END
            WHERE id = ?
            """,
            (
                data.get("company_name") or "",
                data.get("address") or "",
                data.get("city") or "",
                data.get("state") or "",
                data.get("country") or "",
                data.get("pincode") or "",
                1 if data.get("multiple_locations") else 0,
                data.get("source") or "",
                data.get("source_url") or "",
                data.get("evidence") or "",
                data.get("confidence") or "",
                data.get("status") or "pending",
                data.get("error") or "",
                1 if data.get("needs_review") else 0,
                _utc_now(),
                data.get("search_queries") or "",
                data.get("source_links") or "",
                data.get("stage0_status") or "",
                data.get("stage0_reason") or "",
                data.get("final_url") or "",
                int(data.get("http_code") or 0),
                int(data.get("http_code") or 0),
                row_id,
            ),
        )
        self.conn.commit()

    def get_all_rows(self) -> list[dict[str, Any]]:
        cur = self.conn.execute("SELECT * FROM companies ORDER BY id ASC")
        return [dict(row) for row in cur.fetchall()]

    def summary_counts(self) -> dict[str, Any]:
        rows = self.get_all_rows()
        by_status: dict[str, int] = {}
        by_source: dict[str, int] = {}
        needs_review_count = 0
        for r in rows:
            st = r["status"] or "pending"
            by_status[st] = by_status.get(st, 0) + 1
            src = r["source"] or "none"
            by_source[src] = by_source.get(src, 0) + 1
            if r["needs_review"]:
                needs_review_count += 1
        return {
            "total": len(rows),
            "by_status": by_status,
            "by_source": by_source,
            "needs_review": needs_review_count,
        }
