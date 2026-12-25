"""Durable SQLite persistence for Jimeng single-account state, canvas binding, and calls."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime
import json
from pathlib import Path
import sqlite3
from typing import Any


def utcnow() -> str:
    return datetime.now(UTC).isoformat()


class JimengStore:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._init_schema()

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.db_path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")
            yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self.connect() as db:
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS account_state (
                    account_id TEXT PRIMARY KEY,
                    organization_id TEXT NOT NULL,
                    display_name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    is_default INTEGER NOT NULL DEFAULT 1,
                    proxy_id TEXT,
                    proxy_url TEXT,
                    authorized INTEGER NOT NULL DEFAULT 0,
                    upstream_user_id TEXT,
                    upstream_display_name TEXT,
                    vip_level TEXT,
                    vip_expires_at TEXT,
                    available_credits TEXT,
                    credits_details_json TEXT,
                    token_expires_at TEXT,
                    last_refresh_at TEXT,
                    last_refresh_error TEXT,
                    last_account_obs_at TEXT,
                    canvas_project_id TEXT,
                    canvas_web_url TEXT,
                    revision INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL
                )
                """
            )
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS calls (
                    call_id TEXT PRIMARY KEY,
                    organization_id TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    domain_task_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    request_digest TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    capability_id TEXT NOT NULL,
                    model_id TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    upstream_model TEXT NOT NULL,
                    submit_id TEXT NOT NULL,
                    canvas_project_id TEXT,
                    node_id TEXT,
                    resource_id TEXT,
                    source_call_id TEXT,
                    sample_expires_at TEXT,
                    accepted INTEGER,
                    state TEXT NOT NULL,
                    reason_code TEXT,
                    budget_credits TEXT,
                    settlement_credits TEXT,
                    result_path TEXT,
                    validation_run INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(organization_id, idempotency_key)
                )
                """
            )

    def ensure_account(self, organization_id: str, account_id: str = "jimeng-main") -> dict[str, Any]:
        now = utcnow()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """
                INSERT OR IGNORE INTO account_state (
                    account_id, organization_id, display_name, status, is_default, revision, updated_at
                ) VALUES (?, ?, ?, 'active', 1, 1, ?)
                """,
                (account_id, organization_id, "即梦主账号", now),
            )
            row = db.execute("SELECT * FROM account_state WHERE account_id=?", (account_id,)).fetchone()
            db.execute("COMMIT")
        return self._row_to_account(row)

    def get_account(self, account_id: str = "jimeng-main") -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM account_state WHERE account_id=?", (account_id,)).fetchone()
        return self._row_to_account(row) if row else None

    def update_account_patch(
        self,
        account_id: str,
        *,
        expected_revision: int,
        display_name: str | None = None,
        status: str | None = None,
        proxy_id: str | None = None,
        proxy_url: str | None = None,
        update_proxy: bool = False,
    ) -> dict[str, Any]:
        now = utcnow()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM account_state WHERE account_id=?", (account_id,)).fetchone()
            if row is None:
                db.execute("ROLLBACK")
                raise KeyError("account_not_found")
            if int(row["revision"]) != expected_revision:
                db.execute("ROLLBACK")
                raise ValueError("revision_conflict")
            new_name = display_name if display_name is not None else row["display_name"]
            new_status = status if status is not None else row["status"]
            new_proxy_id = proxy_id if update_proxy else row["proxy_id"]
            new_proxy_url = proxy_url if update_proxy else row["proxy_url"]
            new_rev = int(row["revision"]) + 1
            db.execute(
                """
                UPDATE account_state
                SET display_name=?, status=?, proxy_id=?, proxy_url=?, revision=?, updated_at=?
                WHERE account_id=?
                """,
                (new_name, new_status, new_proxy_id, new_proxy_url, new_rev, now, account_id),
            )
            updated = db.execute("SELECT * FROM account_state WHERE account_id=?", (account_id,)).fetchone()
            db.execute("COMMIT")
        return self._row_to_account(updated)

    def save_account_observation(
        self,
        account_id: str,
        *,
        authorized: bool | None = None,
        upstream_user_id: str | None = None,
        upstream_display_name: str | None = None,
        vip_level: str | None = None,
        vip_expires_at: str | None = None,
        available_credits: str | None = None,
        credits_details: list[dict[str, Any]] | None = None,
        token_expires_at: str | None = None,
        last_refresh_at: str | None = None,
        last_refresh_error: str | None = None,
        clear_refresh_error: bool = False,
        last_account_obs_at: str | None = None,
        canvas_project_id: str | None = None,
        canvas_web_url: str | None = None,
    ) -> dict[str, Any]:
        now = utcnow()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM account_state WHERE account_id=?", (account_id,)).fetchone()
            if row is None:
                db.execute("ROLLBACK")
                raise KeyError("account_not_found")
            fields = {
                "authorized": int(authorized) if authorized is not None else row["authorized"],
                "upstream_user_id": upstream_user_id if upstream_user_id is not None else row["upstream_user_id"],
                "upstream_display_name": upstream_display_name
                if upstream_display_name is not None
                else row["upstream_display_name"],
                "vip_level": vip_level if vip_level is not None else row["vip_level"],
                "vip_expires_at": vip_expires_at if vip_expires_at is not None else row["vip_expires_at"],
                "available_credits": available_credits
                if available_credits is not None
                else row["available_credits"],
                "credits_details_json": json.dumps(credits_details, ensure_ascii=False)
                if credits_details is not None
                else row["credits_details_json"],
                "token_expires_at": token_expires_at if token_expires_at is not None else row["token_expires_at"],
                "last_refresh_at": last_refresh_at if last_refresh_at is not None else row["last_refresh_at"],
                "last_refresh_error": None
                if clear_refresh_error
                else (last_refresh_error if last_refresh_error is not None else row["last_refresh_error"]),
                "last_account_obs_at": last_account_obs_at
                if last_account_obs_at is not None
                else row["last_account_obs_at"],
                "canvas_project_id": canvas_project_id
                if canvas_project_id is not None
                else row["canvas_project_id"],
                "canvas_web_url": canvas_web_url if canvas_web_url is not None else row["canvas_web_url"],
                "updated_at": now,
            }
            db.execute(
                """
                UPDATE account_state SET
                    authorized=:authorized,
                    upstream_user_id=:upstream_user_id,
                    upstream_display_name=:upstream_display_name,
                    vip_level=:vip_level,
                    vip_expires_at=:vip_expires_at,
                    available_credits=:available_credits,
                    credits_details_json=:credits_details_json,
                    token_expires_at=:token_expires_at,
                    last_refresh_at=:last_refresh_at,
                    last_refresh_error=:last_refresh_error,
                    last_account_obs_at=:last_account_obs_at,
                    canvas_project_id=:canvas_project_id,
                    canvas_web_url=:canvas_web_url,
                    updated_at=:updated_at
                WHERE account_id=:account_id
                """,
                {**fields, "account_id": account_id},
            )
            updated = db.execute("SELECT * FROM account_state WHERE account_id=?", (account_id,)).fetchone()
            db.execute("COMMIT")
        return self._row_to_account(updated)

    def create_call_intent(self, record: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """Insert new call intent or return existing idempotent record (created=False)."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT * FROM calls WHERE organization_id=? AND idempotency_key=?",
                (record["organization_id"], record["idempotency_key"]),
            ).fetchone()
            if existing is not None:
                db.execute("COMMIT")
                if existing["request_digest"] not in (record["request_digest"], record.get("legacy_digest")):
                    raise ValueError("idempotency_conflict")
                return self._row_to_call(existing), False
            db.execute(
                """
                INSERT INTO calls (
                    call_id, organization_id, project_id, user_id, domain_task_id,
                    idempotency_key, request_digest, account_id, capability_id,
                    model_id, operation, upstream_model, submit_id, canvas_project_id,
                    source_call_id, accepted, state, budget_credits, validation_run,
                    created_at, updated_at
                ) VALUES (
                    :call_id, :organization_id, :project_id, :user_id, :domain_task_id,
                    :idempotency_key, :request_digest, :account_id, :capability_id,
                    :model_id, :operation, :upstream_model, :submit_id, :canvas_project_id,
                    :source_call_id, NULL, 'submitting', :budget_credits, :validation_run,
                    :created_at, :updated_at
                )
                """,
                record,
            )
            row = db.execute("SELECT * FROM calls WHERE call_id=?", (record["call_id"],)).fetchone()
            db.execute("COMMIT")
        return self._row_to_call(row), True

    def update_call(self, call_id: str, **updates: Any) -> dict[str, Any]:
        updates["updated_at"] = utcnow()
        cols = ", ".join(f"{k}=:{k}" for k in updates)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(f"UPDATE calls SET {cols} WHERE call_id=:call_id", {**updates, "call_id": call_id})
            row = db.execute("SELECT * FROM calls WHERE call_id=?", (call_id,)).fetchone()
            db.execute("COMMIT")
        return self._row_to_call(row)

    def get_call(self, call_id: str, *, organization_id: str | None = None) -> dict[str, Any] | None:
        with self.connect() as db:
            if organization_id:
                row = db.execute(
                    "SELECT * FROM calls WHERE call_id=? AND organization_id=?", (call_id, organization_id)
                ).fetchone()
            else:
                row = db.execute("SELECT * FROM calls WHERE call_id=?", (call_id,)).fetchone()
        return self._row_to_call(row) if row else None

    def get_call_by_idempotency(self, organization_id: str, idempotency_key: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM calls WHERE organization_id=? AND idempotency_key=?",
                (organization_id, idempotency_key),
            ).fetchone()
        return self._row_to_call(row) if row else None

    def list_calls(self, organization_id: str, *, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT * FROM calls WHERE organization_id=? ORDER BY created_at DESC LIMIT ? OFFSET ?",
                (organization_id, max(1, min(limit, 200)), max(0, offset)),
            ).fetchall()
        return [self._row_to_call(r) for r in rows]

    def count_validation_runs(self, capability_id: str) -> int:
        with self.connect() as db:
            row = db.execute(
                "SELECT COUNT(*) FROM calls WHERE capability_id=? AND validation_run=1 AND (accepted IS NULL OR accepted=1)",
                (capability_id,),
            ).fetchone()
        return int(row[0])

    def activity_counts(self) -> tuple[int, int]:
        with self.connect() as db:
            active = db.execute(
                "SELECT COUNT(*) FROM calls WHERE state IN ('submitting', 'accepted', 'running', 'acceptance_unknown')"
            ).fetchone()[0]
            submitted = db.execute("SELECT COUNT(*) FROM calls WHERE accepted=1").fetchone()[0]
        return int(active), int(submitted)

    @staticmethod
    def _row_to_account(row: sqlite3.Row) -> dict[str, Any]:
        details = []
        if row["credits_details_json"]:
            try:
                details = json.loads(row["credits_details_json"])
            except json.JSONDecodeError:
                details = []
        return {
            "account_id": row["account_id"],
            "organization_id": row["organization_id"],
            "display_name": row["display_name"],
            "status": row["status"],
            "is_default": bool(row["is_default"]),
            "proxy_id": row["proxy_id"],
            "proxy_url": row["proxy_url"],
            "authorized": bool(row["authorized"]),
            "upstream_user_id": row["upstream_user_id"],
            "upstream_display_name": row["upstream_display_name"],
            "vip_level": row["vip_level"],
            "vip_expires_at": row["vip_expires_at"],
            "available_credits": row["available_credits"],
            "credits_details": details,
            "token_expires_at": row["token_expires_at"],
            "last_refresh_at": row["last_refresh_at"],
            "last_refresh_error": row["last_refresh_error"],
            "last_account_obs_at": row["last_account_obs_at"],
            "canvas_project_id": row["canvas_project_id"],
            "canvas_web_url": row["canvas_web_url"],
            "revision": int(row["revision"]),
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _row_to_call(row: sqlite3.Row) -> dict[str, Any]:
        acc = row["accepted"]
        return {
            "call_id": row["call_id"],
            "organization_id": row["organization_id"],
            "project_id": row["project_id"],
            "user_id": row["user_id"],
            "domain_task_id": row["domain_task_id"],
            "idempotency_key": row["idempotency_key"],
            "account_id": row["account_id"],
            "capability_id": row["capability_id"],
            "model_id": row["model_id"],
            "operation": row["operation"],
            "upstream_model": row["upstream_model"],
            "submit_id": row["submit_id"],
            "canvas_project_id": row["canvas_project_id"],
            "node_id": row["node_id"],
            "resource_id": row["resource_id"],
            "source_call_id": row["source_call_id"],
            "sample_expires_at": row["sample_expires_at"],
            "accepted": None if acc is None else bool(acc),
            "state": row["state"],
            "reason_code": row["reason_code"],
            "budget_credits": row["budget_credits"],
            "settlement_credits": row["settlement_credits"],
            "result_path": row["result_path"],
            "validation_run": bool(row["validation_run"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
