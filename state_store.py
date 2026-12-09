"""Small transactional state store for a single Railway worker.

SQLite must live on Railway's persistent volume. This is not a multi-replica
database; run one worker until a server database and distributed locking exist.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path


class StateStore:
    SCHEMA_VERSION = 1
    ORDER_TRANSITIONS = {
        "PENDING": {"SUBMITTED", "UNKNOWN", "REJECTED"},
        "SUBMITTED": {"UNKNOWN", "OPEN", "PARTIALLY_FILLED", "PARTIAL_CLOSED", "FILLED", "CANCELED", "REJECTED", "EXPIRED"},
        "UNKNOWN": {"UNKNOWN", "OPEN", "PARTIALLY_FILLED", "PARTIAL_CLOSED", "FILLED", "CANCELED", "REJECTED", "EXPIRED"},
        "OPEN": {"UNKNOWN", "OPEN", "PARTIALLY_FILLED", "PARTIAL_CLOSED", "FILLED", "CANCELED", "REJECTED", "EXPIRED"},
        "PARTIALLY_FILLED": {"UNKNOWN", "PARTIALLY_FILLED", "PARTIAL_CLOSED", "FILLED", "CANCELED", "REJECTED", "EXPIRED"},
    }
    TERMINAL = {"FILLED", "PARTIAL_CLOSED", "CANCELED", "REJECTED", "EXPIRED"}

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._initialize()

    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _initialize(self):
        with self._lock, closing(self._connect()) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                    description TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS dashboard_sessions (
                    digest TEXT PRIMARY KEY, role TEXT NOT NULL CHECK (role IN ('operator','viewer')),
                    actor TEXT NOT NULL, idle_expires BIGINT NOT NULL, absolute_expires BIGINT NOT NULL,
                    revoked_at BIGINT, binding TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value_json TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS positions (symbol TEXT PRIMARY KEY, value_json TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS order_intents (
                    client_order_id TEXT PRIMARY KEY, symbol TEXT NOT NULL, side TEXT NOT NULL,
                    amount TEXT NOT NULL, state TEXT NOT NULL, exchange_order_id TEXT,
                    filled TEXT NOT NULL DEFAULT '0', average TEXT, request_json TEXT NOT NULL,
                    response_json TEXT, applied INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
                );
                CREATE TABLE IF NOT EXISTS order_dispatches (
                    attempt_id TEXT PRIMARY KEY, client_order_id TEXT NOT NULL
                        REFERENCES order_intents(client_order_id),
                    state TEXT NOT NULL CHECK (state IN ('PENDING','UNCERTAIN','NO_FILL','ACK')),
                    exchange_order_id TEXT
                );
                CREATE INDEX IF NOT EXISTS order_dispatches_parent_idx
                    ON order_dispatches(client_order_id);
                CREATE TABLE IF NOT EXISTS audit_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, event_type TEXT NOT NULL,
                    details_json TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
                );
                CREATE TABLE IF NOT EXISTS trades (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, source_id TEXT NOT NULL UNIQUE,
                    payload TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
                );
                CREATE TABLE IF NOT EXISTS live_manual_orders (
                    client_order_id TEXT PRIMARY KEY, symbol TEXT NOT NULL, side TEXT NOT NULL,
                    amount TEXT NOT NULL, state TEXT NOT NULL, exchange_order_id TEXT,
                    filled TEXT NOT NULL DEFAULT '0', average TEXT, request_json TEXT NOT NULL,
                    response_json TEXT, created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
                );
                CREATE INDEX IF NOT EXISTS live_manual_orders_created_idx ON live_manual_orders(created_at);
                CREATE TABLE IF NOT EXISTS live_manual_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, event_type TEXT NOT NULL,
                    details_json TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
                );
                CREATE TABLE IF NOT EXISTS live_manual_state (
                    key TEXT PRIMARY KEY, value_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS trades_created_idx ON trades (created_at);
                INSERT OR IGNORE INTO schema_migrations (version, description)
                VALUES (1, 'Base schema: state, positions, order_intents, audit_events');
            """)

    def get_schema_version(self) -> int:
        """Return the current schema migration version (F-17)."""
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
            return int(row[0]) if row and row[0] is not None else 0

    def create_backup(self, backup_path: str | Path | None = None) -> Path:
        """Create a consistent online SQLite backup (F-17)."""
        if backup_path is None:
            ts = int(time.time() * 1000)
            backup_path = self.path.with_name(f"{self.path.stem}_backup_{ts}.db")
        else:
            backup_path = Path(backup_path)
            backup_path.parent.mkdir(parents=True, exist_ok=True)

        with self._lock, closing(self._connect()) as src, closing(sqlite3.connect(backup_path)) as dst:
            src.backup(dst)

        return backup_path

    def snapshot_and_reset_for_testnet_wipe(self, operator_reason: str, export_path: str | Path | None = None) -> dict:
        """Snapshot evidence of a Testnet reset without rewriting trading state.

        Kept under its legacy name for script compatibility. A text reason is
        not proof that exchange orders/positions are gone, so this method must
        never cancel local intents or erase tracked positions/baselines.
        """
        if not operator_reason or not operator_reason.strip():
            raise ValueError("Operator reason is required for Testnet reset recovery")

        backup_file = self.create_backup()
        positions = self.read_positions()
        unresolved = self.unresolved_orders()

        export_data = {
            "timestamp": int(time.time() * 1000),
            "operator_reason": operator_reason.strip(),
            "backup_file": str(backup_file),
            "positions": positions,
            "unresolved_orders": unresolved,
            "state_preserved": True,
            "next_action": "Keep trading paused and reconcile each exchange order and position before changing local state.",
        }

        if export_path:
            out_p = Path(export_path)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            with open(out_p, "w", encoding="utf-8") as f:
                json.dump(export_data, f, indent=2)

        with self._lock, closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO audit_events(event_type, details_json) VALUES(?,?)",
                ("testnet_reset_review_required", json.dumps(export_data, allow_nan=False))
            )
            conn.commit()
        return export_data

    def quick_check(self):
        with closing(self._connect()) as conn:
            return conn.execute("PRAGMA quick_check").fetchone()[0]


    def issue_dashboard_session(self, digest, role, actor, now, idle_expires, absolute_expires, binding):
        with self._lock, closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM dashboard_sessions WHERE revoked_at IS NOT NULL OR idle_expires<=? "
                         "OR absolute_expires<=?", (now, now))
            count = conn.execute("SELECT COUNT(*) AS count FROM dashboard_sessions").fetchone()
            if count["count"] >= 10000:
                raise ValueError("Dashboard session capacity reached")
            conn.execute("INSERT INTO dashboard_sessions(digest,role,actor,idle_expires,absolute_expires,binding) "
                         "VALUES(?,?,?,?,?,?)", (digest, role, actor, idle_expires, absolute_expires, binding))
            conn.commit()

    def lookup_dashboard_session(self, digest, now, idle_expires=None):
        with self._lock, closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            valid = "digest=? AND revoked_at IS NULL AND idle_expires>? AND absolute_expires>?"
            fields = "role,actor,idle_expires,absolute_expires,binding"
            if idle_expires is None:
                row = conn.execute("SELECT " + fields + " FROM dashboard_sessions WHERE " + valid,
                                   (digest, now, now)).fetchone()
            else:
                row = conn.execute("UPDATE dashboard_sessions SET idle_expires=MIN(absolute_expires,?) WHERE "
                                   + valid + " RETURNING " + fields,
                                   (idle_expires, digest, now, now)).fetchone()
            conn.commit()
            return dict(row) if row else None

    def revoke_dashboard_session(self, digest, now):
        with self._lock, closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE dashboard_sessions SET revoked_at=? WHERE digest=?", (now, digest))
            conn.commit()

    def read_state(self, key):
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT value_json FROM state WHERE key=?", (key,)).fetchone()
            return json.loads(row[0]) if row else None

    def write_state(self, key, value):
        encoded = json.dumps(value, allow_nan=False, separators=(",", ":"))
        with self._lock, closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT INTO state(key,value_json) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json", (key, encoded))
            conn.commit()

    def review_demo_asset_balance(self, *, asset, expected_baseline, new_baseline, details):
        """Atomically save an operator-reviewed Demo baseline and its audit event."""
        if not isinstance(asset, str) or not asset.isalnum() or not isinstance(expected_baseline, dict) or not isinstance(details, dict):
            raise ValueError("Invalid Demo balance review")
        encoded_details = json.dumps(details, allow_nan=False, separators=(",", ":"))
        with self._lock, closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT value_json FROM state WHERE key='baseline_asset_balances'").fetchone()
            current = json.loads(row[0]) if row else None
            if current != expected_baseline:
                conn.rollback()
                return False
            current = dict(current)
            current[asset] = str(new_baseline)
            conn.execute(
                "UPDATE state SET value_json=? WHERE key='baseline_asset_balances'",
                (json.dumps(current, allow_nan=False, separators=(",", ":")),),
            )
            conn.execute(
                "INSERT INTO audit_events(event_type,details_json) VALUES(?,?)",
                ("demo_asset_balance_rebased_after_review", encoded_details),
            )
            conn.commit()
            return True

    def reconcile_verified_asset_fee(self, *, asset, expected_baseline, new_baseline,
                                     position_symbol=None, expected_position_amount=None,
                                     updated_position=None, details):
        """Atomically apply a fill-verified third-asset fee to baseline/position state."""
        if not isinstance(asset, str) or not asset.isalnum() or not isinstance(details, dict):
            raise ValueError("Invalid verified fee reconciliation")
        encoded_details = json.dumps(details, allow_nan=False, separators=(",", ":"))
        with self._lock, closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT value_json FROM state WHERE key='baseline_asset_balances'").fetchone()
            if not row:
                conn.rollback()
                return False
            baseline = json.loads(row[0])
            if not isinstance(baseline, dict) or str(baseline.get(asset)) != str(expected_baseline):
                conn.rollback()
                return False
            baseline[asset] = str(new_baseline)
            if position_symbol is not None:
                if (not isinstance(position_symbol, str) or not isinstance(updated_position, dict)
                        or expected_position_amount is None):
                    conn.rollback()
                    return False
                position_row = conn.execute(
                    "SELECT value_json FROM positions WHERE symbol=?", (position_symbol,)
                ).fetchone()
                if not position_row:
                    conn.rollback()
                    return False
                position = json.loads(position_row[0])
                if str(position.get("amount")) != str(expected_position_amount):
                    conn.rollback()
                    return False
                conn.execute(
                    "UPDATE positions SET value_json=? WHERE symbol=?",
                    (json.dumps(updated_position, allow_nan=False, separators=(",", ":")), position_symbol),
                )
            conn.execute(
                "UPDATE state SET value_json=? WHERE key='baseline_asset_balances'",
                (json.dumps(baseline, allow_nan=False, separators=(",", ":")),),
            )
            conn.execute(
                "INSERT INTO audit_events(event_type,details_json) VALUES(?,?)",
                ("verified_asset_fee_reconciled", encoded_details),
            )
            conn.commit()
        return True

    def read_positions(self):
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT symbol,value_json FROM positions ORDER BY symbol").fetchall()
            return {row["symbol"]: json.loads(row["value_json"]) for row in rows}

    def write_positions(self, positions):
        encoded = [(symbol, json.dumps(value, allow_nan=False, separators=(",", ":"))) for symbol, value in positions.items()]
        with self._lock, closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM positions")
            conn.executemany("INSERT INTO positions(symbol,value_json) VALUES(?,?)", encoded)
            conn.commit()

    def create_order_intent(self, client_order_id, symbol, side, amount, request):
        side_value = side.upper()
        amount_value = str(amount)
        details = {"symbol": symbol, "side": side.lower(), "amount": str(amount), "state": "PENDING",
                   "source": request.get("source", "unknown") if isinstance(request, dict) else "unknown"}
        with self._lock, closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO order_intents(client_order_id,symbol,side,amount,state,request_json) VALUES(?,?,?,?,?,?)",
                (client_order_id, symbol, side_value, amount_value, "PENDING", json.dumps(request, allow_nan=False)),
            )
            conn.execute("INSERT INTO order_dispatches(attempt_id,client_order_id,state) VALUES(?,?,'PENDING')",
                         (client_order_id, client_order_id))
            conn.execute("INSERT INTO audit_events(event_type,details_json) VALUES(?,?)",
                         ("order_status", json.dumps(details, allow_nan=False)))
            conn.commit()

    def list_order_dispatches(self, client_order_id):
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT * FROM order_dispatches WHERE client_order_id=? ORDER BY attempt_id",
                                (client_order_id,)).fetchall()
            return [dict(row) for row in rows]

    def claim_order_dispatch(self, client_order_id, attempt_id):
        """Cross the irreversible send boundary once, before network I/O."""
        with self._lock, closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            order = conn.execute("SELECT state FROM order_intents WHERE client_order_id=?",
                                 (client_order_id,)).fetchone()
            if order is None or order["state"] != "SUBMITTED":
                raise ValueError("Only an active intent may dispatch")
            rows = conn.execute("SELECT attempt_id,state FROM order_dispatches WHERE client_order_id=?",
                                (client_order_id,)).fetchall()
            if not rows or any(row["state"] != ("PENDING" if row["attempt_id"] == attempt_id else "NO_FILL")
                               for row in rows):
                raise ValueError("Order attempt is already claimed or earlier outcome is unresolved")
            conn.execute("INSERT INTO order_dispatches(attempt_id,client_order_id,state) VALUES(?,?,'PENDING') "
                         "ON CONFLICT(attempt_id) DO NOTHING", (attempt_id, client_order_id))
            cursor = conn.execute("UPDATE order_dispatches SET state='UNCERTAIN' WHERE attempt_id=? "
                                  "AND client_order_id=? AND state='PENDING'", (attempt_id, client_order_id))
            if cursor.rowcount != 1:
                raise ValueError("Order attempt could not be claimed")
            conn.commit()

    def resolve_order_dispatch(self, client_order_id, attempt_id, *, zero_fill, exchange_order_id=None):
        """Save affirmative venue evidence before a replacement can be sent."""
        with self._lock, closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute("UPDATE order_dispatches SET state=?,exchange_order_id=COALESCE(?,exchange_order_id) "
                                  "WHERE attempt_id=? AND client_order_id=? AND state IN ('UNCERTAIN','ACK') "
                                  "AND (exchange_order_id IS NULL OR ? IS NULL OR exchange_order_id=?)",
                                  ("NO_FILL" if zero_fill else "ACK", exchange_order_id, attempt_id, client_order_id,
                                   exchange_order_id, exchange_order_id))
            if cursor.rowcount != 1:
                raise ValueError("Order attempt is missing or venue identity conflicts")
            conn.commit()


    def create_live_manual_order_intent(self, client_order_id, symbol, side, amount, request):
        """Persist an isolated manual-Live intent before any Binance order call."""
        with self._lock, closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO live_manual_orders(client_order_id,symbol,side,amount,state,request_json) VALUES(?,?,?,?,?,?)",
                (client_order_id, symbol, side.upper(), str(amount), "PENDING",
                 json.dumps(request, allow_nan=False, separators=(",", ":"))),
            )
            conn.commit()
        self.append_live_manual_event("order_intent_created", {
            "client_order_id": client_order_id, "symbol": symbol,
            "side": side.lower(), "state": "PENDING",
        })

    def update_live_manual_order(self, client_order_id, state, *, exchange_order_id=None,
                                 filled=None, average=None, response=None):
        allowed = {
            "PENDING": {"SUBMITTED", "UNKNOWN", "OPEN", "PARTIALLY_FILLED", "FILLED", "CANCELED", "EXPIRED", "REJECTED"},
            "SUBMITTED": {"UNKNOWN", "OPEN", "PARTIALLY_FILLED", "FILLED", "CANCELED", "EXPIRED", "REJECTED"},
            "UNKNOWN": {"UNKNOWN", "OPEN", "PARTIALLY_FILLED", "FILLED", "CANCELED", "EXPIRED", "REJECTED"},
            "OPEN": {"UNKNOWN", "OPEN", "PARTIALLY_FILLED", "FILLED", "CANCELED", "EXPIRED", "REJECTED"},
            "PARTIALLY_FILLED": {"UNKNOWN", "PARTIALLY_FILLED", "FILLED", "CANCELED", "EXPIRED", "REJECTED"},
            "FILLED": {"FILLED"}, "CANCELED": {"CANCELED"},
            "EXPIRED": {"EXPIRED"}, "REJECTED": {"REJECTED"},
        }
        row = self.get_live_manual_order(client_order_id)
        if not row or state not in allowed.get(row["state"], set()):
            raise ValueError("Invalid or missing live manual order-state transition")
        response_json = json.dumps(response, allow_nan=False, separators=(",", ":")) if response is not None else None
        with self._lock, closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE live_manual_orders SET state=?,exchange_order_id=COALESCE(?,exchange_order_id),filled=COALESCE(?,filled),average=COALESCE(?,average),response_json=COALESCE(?,response_json),updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE client_order_id=?",
                (state, exchange_order_id, str(filled) if filled is not None else None,
                 str(average) if average is not None else None, response_json, client_order_id),
            )
            conn.commit()
        self.append_live_manual_event("order_state_changed", {
            "client_order_id": client_order_id, "symbol": row["symbol"],
            "side": row["side"].lower(), "state": state,
            "filled": str(filled) if filled is not None else row["filled"],
        })

    @staticmethod
    def _decode_live_manual_order(row):
        item = dict(row)
        for field in ("request_json", "response_json"):
            if item.get(field):
                try:
                    item[field] = json.loads(item[field])
                except (TypeError, ValueError, json.JSONDecodeError):
                    item[field] = None
        return item

    def get_live_manual_order(self, client_order_id):
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM live_manual_orders WHERE client_order_id=?", (client_order_id,)).fetchone()
        return self._decode_live_manual_order(row) if row else None

    def list_live_manual_orders(self, limit=100):
        limit = max(1, min(int(limit), 500))
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT * FROM live_manual_orders ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [self._decode_live_manual_order(row) for row in rows]

    def unresolved_live_manual_orders(self):
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM live_manual_orders WHERE state IN ('PENDING','SUBMITTED','UNKNOWN','OPEN','PARTIALLY_FILLED') ORDER BY created_at"
            ).fetchall()
        return [self._decode_live_manual_order(row) for row in rows]

    def append_live_manual_event(self, event_type, details):
        encoded = json.dumps(details, allow_nan=False, separators=(",", ":"))
        with self._lock, closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT INTO live_manual_events(event_type,details_json) VALUES(?,?)", (event_type, encoded))
            conn.commit()

    def list_live_manual_events(self, limit=100):
        limit = max(1, min(int(limit), 500))
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT id,event_type,details_json,created_at FROM live_manual_events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [{"id": row["id"], "event_type": row["event_type"],
                 "details": json.loads(row["details_json"]), "created_at": row["created_at"]} for row in rows]

    def read_live_manual_state(self, key):
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT value_json FROM live_manual_state WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def write_live_manual_state(self, key, value):
        encoded = json.dumps(value, allow_nan=False, separators=(",", ":"))
        with self._lock, closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT INTO live_manual_state(key,value_json) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json", (key, encoded))
            conn.commit()

    def update_order(self, client_order_id, state, *, exchange_order_id=None, filled=None,
                     average=None, response=None, require_idle_dispatches=False):
        filled_value = str(filled) if filled is not None else None
        average_value = str(average) if average is not None else None
        with self._lock, closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute("SELECT * FROM order_intents WHERE client_order_id=?", (client_order_id,)).fetchone()
            row = dict(existing) if existing else None
            if not row or state not in self.ORDER_TRANSITIONS.get(row["state"], set()):
                raise ValueError("Invalid or missing order-state transition")
            if require_idle_dispatches:
                active = conn.execute("SELECT 1 FROM order_dispatches WHERE client_order_id=? "
                                      "AND state IN ('UNCERTAIN','ACK') LIMIT 1",
                                      (client_order_id,)).fetchone()
                if active is not None or Decimal(row["filled"]) != 0:
                    raise ValueError("Cannot retire an intent with active dispatches or recorded fills")
            conn.execute(
                "UPDATE order_intents SET state=?,exchange_order_id=COALESCE(?,exchange_order_id),filled=COALESCE(?,filled),average=COALESCE(?,average),response_json=COALESCE(?,response_json),updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE client_order_id=?",
                (state, exchange_order_id, filled_value, average_value, json.dumps(response, allow_nan=False) if response is not None else None, client_order_id),
            )
            details = {
                "symbol": row["symbol"],
                "side": row["side"].lower(),
                "amount": row["amount"],
                "state": state,
            }
            try:
                request = row.get("request_json") or "{}"
                if isinstance(request, str):
                    request = json.loads(request)
                details["source"] = request.get("source", "unknown") if isinstance(request, dict) else "unknown"
            except (TypeError, ValueError, json.JSONDecodeError):
                details["source"] = "unknown"
            if filled_value is not None:
                details["filled"] = filled_value
            if average_value is not None:
                details["average"] = average_value
            conn.execute("INSERT INTO audit_events(event_type,details_json) VALUES(?,?)",
                         ("order_status", json.dumps(details, allow_nan=False)))
            conn.commit()

    def get_order(self, client_order_id):
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM order_intents WHERE client_order_id=?", (client_order_id,)).fetchone()
            return dict(row) if row else None

    def list_order_intents(self, limit=2000):
        """Return recent order intents for exact audit correlation; never changes state."""
        limit = max(1, min(int(limit), 10000))
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM order_intents ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            for field in ("request_json", "response_json"):
                if isinstance(item.get(field), str):
                    try:
                        item[field] = json.loads(item[field])
                    except (TypeError, ValueError, json.JSONDecodeError):
                        item[field] = None
            result.append(item)
        return result

    def is_known_client_order(self, client_order_id: str) -> bool:
        if not client_order_id:
            return False
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT 1 FROM order_intents WHERE client_order_id=?", (client_order_id,)).fetchone()
            return row is not None

    def mark_order_applied(self, client_order_id):
        with self._lock, closing(self._connect()) as conn:
            conn.execute("UPDATE order_intents SET applied=1,updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE client_order_id=? AND state IN ('FILLED','PARTIAL_CLOSED','CANCELED','REJECTED','EXPIRED')", (client_order_id,))
            if conn.total_changes != 1:
                raise ValueError("Only terminal orders can be marked applied")

    def unresolved_orders(self):
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT * FROM order_intents WHERE state NOT IN ('FILLED','PARTIAL_CLOSED','CANCELED','REJECTED','EXPIRED') OR applied=0 ORDER BY created_at").fetchall()
            return [dict(row) for row in rows]

    def append_event(self, event_type, details):
        encoded = json.dumps(details, allow_nan=False, separators=(",", ":"))
        with self._lock, closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO audit_events(event_type,details_json) VALUES(?,?)",
                (event_type, encoded),
            )
            if event_type == "market_check":
                # Keep the market-decision history bounded without pruning order/risk audit records.
                conn.execute("""
                    DELETE FROM audit_events
                    WHERE event_type='market_check'
                      AND id NOT IN (
                          SELECT id FROM audit_events
                          WHERE event_type='market_check'
                          ORDER BY id DESC LIMIT 20000
                      )
                """)
            conn.commit()

    def list_events(self, limit=100, *, event_type=None, event_types=None, exclude_event_type=None):
        """Return recent audit events; callers must sanitize details before exposing them."""
        limit = max(1, min(int(limit), 2000))
        where = ""
        params = []
        if event_types is not None:
            types = sorted({str(item) for item in event_types if item})
            if not types:
                return []
            where = f" WHERE event_type IN ({','.join('?' for _ in types)})"
            params.extend(types)
        elif event_type is not None:
            where = " WHERE event_type=?"
            params.append(event_type)
        elif exclude_event_type is not None:
            where = " WHERE event_type<>?"
            params.append(exclude_event_type)
        params.append(limit)
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT id,event_type,details_json,created_at FROM audit_events{where} ORDER BY id DESC LIMIT ?",
                params,
            ).fetchall()
            return [
                {
                    "id": row["id"],
                    "event_type": row["event_type"],
                    "details": json.loads(row["details_json"]),
                    "created_at": row["created_at"],
                }
                for row in rows
            ]

    def append_trade(self, trade: dict):
        """Append a trade record; identical payloads are deduplicated by hash."""
        payload = json.dumps(trade, allow_nan=False, separators=(",", ":"))
        source_id = "runtime:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()
        created_at = str(trade.get("timestamp") or datetime.now(timezone.utc).isoformat())
        with self._lock, closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT OR IGNORE INTO trades(source_id,payload,created_at) VALUES(?,?,?)",
                (source_id, payload, created_at),
            )
            conn.commit()

    def list_trades(self, limit=5000) -> list:
        """Return trades oldest-first, matching the PostgreSQL store's ordering."""
        limit = max(1, min(int(limit), 20000))
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT payload FROM trades ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [json.loads(row["payload"]) for row in reversed(rows)]

    def update_trade_by_order_id(self, order_id: str, symbol: str, trade: dict) -> bool:
        """Atomically replace one uniquely matched durable trade record."""
        payload = json.dumps(trade, allow_nan=False, separators=(",", ":"))
        source_id = "runtime:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()
        with self._lock, closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute("SELECT id, payload FROM trades").fetchall()
            matches = []
            for row in rows:
                try:
                    saved = json.loads(row["payload"])
                except (TypeError, ValueError):
                    continue
                if (saved.get("action") == "SELL" and saved.get("symbol") == symbol
                        and str(saved.get("order_id") or "") == str(order_id)):
                    matches.append(row["id"])
            if len(matches) != 1:
                conn.rollback()
                return False
            conn.execute(
                "UPDATE trades SET source_id=?, payload=? WHERE id=?",
                (source_id, payload, matches[0]),
            )
            conn.commit()
        return True
