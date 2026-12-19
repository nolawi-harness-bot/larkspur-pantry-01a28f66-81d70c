"""Shared SQLite WAL state helper for generated product subprocesses (approval intents & entity decisions)."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class ProductStateClient:
    """Thread-safe SQLite WAL client scoped to (run_id, product_id) for generated product apps."""

    def __init__(self, db_path: str | Path, *, run_id: str, product_id: str) -> None:
        self.db_path = Path(db_path)
        self.run_id = run_id
        self.product_id = product_id
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._init_tables()

    def _init_tables(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS pending_approvals (
                    approval_id TEXT NOT NULL,
                    product_id TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    order_id TEXT NOT NULL,
                    line_id TEXT,
                    policy_version TEXT NOT NULL,
                    action TEXT NOT NULL,
                    amount_cents INTEGER NOT NULL,
                    reason TEXT NOT NULL,
                    rules_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    decided_at TEXT,
                    PRIMARY KEY (run_id, approval_id)
                );

                CREATE TABLE IF NOT EXISTS ticket_decisions (
                    product_id TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    policy_version TEXT NOT NULL,
                    action TEXT NOT NULL,
                    amount_cents INTEGER NOT NULL,
                    target_status TEXT NOT NULL,
                    deliver_status TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    rules_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (product_id, ticket_id)
                );

                CREATE TABLE IF NOT EXISTS product_kv (
                    product_id TEXT NOT NULL,
                    key TEXT NOT NULL,
                    value_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (product_id, key)
                );
                """
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------
    # C1 Q2.3: Save approval intent BEFORE calling approval tool
    # ------------------------------------------------------------------
    def save_approval_intent(
        self,
        *,
        intent_key: str,
        ticket_id: str,
        order_id: str,
        line_id: str | None,
        policy_version: str,
        action: str,
        amount_cents: int,
        reason: str,
        rules: list[str],
    ) -> dict[str, Any]:
        now = _utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO pending_approvals (
                    approval_id, product_id, run_id, ticket_id, order_id, line_id,
                    policy_version, action, amount_cents, reason, rules_json,
                    status, created_at, decided_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'intent_pending', ?, NULL)
                """,
                (
                    intent_key,
                    self.product_id,
                    self.run_id,
                    ticket_id,
                    order_id,
                    line_id,
                    policy_version,
                    action,
                    int(amount_cents),
                    reason,
                    json.dumps(rules, ensure_ascii=False),
                    now,
                ),
            )
            row = self._conn.execute(
                "SELECT * FROM pending_approvals WHERE run_id = ? AND approval_id = ?",
                (self.run_id, intent_key),
            ).fetchone()
            return self._row_to_approval(row) if row else {}

    def bind_approval_id(self, *, intent_key: str, approval_id: str) -> dict[str, Any] | None:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                existing = self._conn.execute(
                    "SELECT * FROM pending_approvals WHERE run_id = ? AND approval_id = ?",
                    (self.run_id, approval_id),
                ).fetchone()
                if existing is not None:
                    self._conn.execute(
                        "DELETE FROM pending_approvals WHERE run_id = ? AND approval_id = ? AND status = 'intent_pending'",
                        (self.run_id, intent_key),
                    )
                    self._conn.execute("COMMIT;")
                    return self._row_to_approval(existing)
                self._conn.execute(
                    """
                    UPDATE pending_approvals
                    SET approval_id = ?, status = 'pending'
                    WHERE run_id = ? AND approval_id = ?
                    """,
                    (approval_id, self.run_id, intent_key),
                )
                row = self._conn.execute(
                    "SELECT * FROM pending_approvals WHERE run_id = ? AND approval_id = ?",
                    (self.run_id, approval_id),
                ).fetchone()
                self._conn.execute("COMMIT;")
                return self._row_to_approval(row) if row else None
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def get_pending_approval(self, approval_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM pending_approvals WHERE run_id = ? AND approval_id = ?",
                (self.run_id, approval_id),
            ).fetchone()
            return self._row_to_approval(row) if row else None

    def find_pending_approval_by_subject(self, subject: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM pending_approvals
                WHERE run_id = ? AND (ticket_id = ? OR order_id = ?)
                ORDER BY created_at DESC LIMIT 1
                """,
                (self.run_id, subject, subject),
            ).fetchone()
            return self._row_to_approval(row) if row else None

    def mark_approval_decided(self, approval_id: str, status: str) -> None:
        now = _utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                UPDATE pending_approvals
                SET status = ?, decided_at = ?
                WHERE run_id = ? AND approval_id = ?
                """,
                (status, now, self.run_id, approval_id),
            )

    def claim_approval_execution(self, approval_id: str) -> bool:
        """Atomically claim a pending approval so duplicate/concurrent webhooks execute AT MOST ONCE."""
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE pending_approvals
                SET status = 'executing'
                WHERE run_id = ? AND approval_id = ? AND status IN ('pending', 'intent_pending')
                """,
                (self.run_id, approval_id),
            )
            return cur.rowcount == 1

    def record_webhook_seen(self, webhook_id: str) -> bool:
        """Return True if webhook_id is new (first time seen), False if duplicate."""
        key = f"wh_seen:{webhook_id}"
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO product_kv (product_id, key, value_json, updated_at)
                VALUES (?, ?, ?, ?)
                """,
                (self.product_id, key, "true", now),
            )
            return cur.rowcount == 1

    @staticmethod
    def _row_to_approval(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "approval_id": row["approval_id"],
            "product_id": row["product_id"],
            "run_id": row["run_id"],
            "ticket_id": row["ticket_id"],
            "order_id": row["order_id"],
            "line_id": row["line_id"],
            "policy_version": row["policy_version"],
            "action": row["action"],
            "amount_cents": int(row["amount_cents"]),
            "reason": row["reason"],
            "rules": json.loads(row["rules_json"]),
            "status": row["status"],
        }

    # ------------------------------------------------------------------
    # Entity decisions (shift-end consistency re-sends under new request_id)
    # ------------------------------------------------------------------
    def save_entity_decision(
        self,
        *,
        entity_id: str,
        policy_version: str,
        action: str,
        amount_cents: int,
        target_status: str,
        deliver_status: str,
        summary: str,
        rules: list[str],
    ) -> None:
        now = _utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO ticket_decisions (
                    product_id, ticket_id, policy_version, action, amount_cents,
                    target_status, deliver_status, summary, rules_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(product_id, ticket_id) DO UPDATE SET
                    action = excluded.action,
                    amount_cents = excluded.amount_cents,
                    target_status = excluded.target_status,
                    deliver_status = excluded.deliver_status,
                    summary = excluded.summary,
                    rules_json = excluded.rules_json,
                    updated_at = excluded.updated_at
                """,
                (
                    self.product_id,
                    entity_id,
                    policy_version,
                    action,
                    int(amount_cents),
                    target_status,
                    deliver_status,
                    summary,
                    json.dumps(rules, ensure_ascii=False),
                    now,
                ),
            )

    def get_entity_decision(self, entity_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM ticket_decisions WHERE product_id = ? AND ticket_id = ?",
                (self.product_id, entity_id),
            ).fetchone()
            if row is None:
                return None
            return {
                "entity_id": row["ticket_id"],
                "policy_version": row["policy_version"],
                "action": row["action"],
                "amount_cents": int(row["amount_cents"]),
                "target_status": row["target_status"],
                "deliver_status": row["deliver_status"],
                "summary": row["summary"],
                "rules": json.loads(row["rules_json"]),
            }

    def set_kv(self, key: str, value: Any) -> None:
        now = _utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO product_kv (product_id, key, value_json, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(product_id, key) DO UPDATE SET
                    value_json = excluded.value_json,
                    updated_at = excluded.updated_at
                """,
                (self.product_id, key, json.dumps(value, ensure_ascii=False), now),
            )

    def get_kv(self, key: str) -> Any:
        with self._lock:
            row = self._conn.execute(
                "SELECT value_json FROM product_kv WHERE product_id = ? AND key = ?",
                (self.product_id, key),
            ).fetchone()
            return json.loads(row["value_json"]) if row else None

    def list_kv_prefix(self, prefix: str) -> list[tuple[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT key, value_json FROM product_kv WHERE product_id = ? AND key LIKE ? ORDER BY key ASC",
                (self.product_id, f"{prefix}%"),
            ).fetchall()
            return [(str(r["key"]), json.loads(r["value_json"])) for r in rows]
