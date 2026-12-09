"""PostgreSQL-backed state store and guarded one-time SQLite import.

Database access is server-side only. Tables live in the non-Data-API schema
bot_private. The source SQLite database and JSONL history are never deleted.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit

try:
    from psycopg import sql
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    from psycopg.rows import dict_row
    from psycopg.types.json import Jsonb
    from psycopg_pool import ConnectionPool
except ImportError:
    sql = None
    conninfo_to_dict = make_conninfo = dict_row = Jsonb = ConnectionPool = None


def _executemany(conn, query, params):
    """Run a batch using psycopg 3's cursor-level executemany API."""
    with conn.cursor() as cursor:
        cursor.executemany(query, params)


def _trade_payload_rows(sqlite_path: str | Path, trades_path: str | Path) -> list[tuple[str, dict, str]]:
    """Read and deduplicate durable SQLite and JSONL trade history.

    Both stores contain a mirror of runtime trades. Hashing the compact JSON
    payload gives a stable id across those mirrors and makes recovery safe to
    repeat after a migration marker already exists.
    """
    rows: dict[str, tuple[str, dict, str]] = {}

    def add(payload, created_at: str | None = None):
        if isinstance(payload, str):
            payload = json.loads(payload)
        if not isinstance(payload, dict):
            raise ValueError("trade entry must be a JSON object")
        encoded = json.dumps(payload, allow_nan=False, separators=(",", ":"))
        source_id = "runtime:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        timestamp = str(payload.get("timestamp") or created_at or datetime.now(timezone.utc).isoformat())
        rows.setdefault(source_id, (source_id, payload, timestamp))

    source = Path(sqlite_path)
    if source.is_file():
        with closing(sqlite3.connect(source)) as conn:
            tables = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )}
            if "trades" in tables:
                for row in conn.execute("SELECT payload, created_at FROM trades ORDER BY id"):
                    try:
                        add(row[0], row[1])
                    except (ValueError, TypeError) as exc:
                        raise RuntimeError("SQLite trade history contains an invalid row; import refused") from exc

    trade_file = Path(trades_path)
    if trade_file.exists():
        with trade_file.open("r", encoding="utf-8") as stream:
            for line_number, raw in enumerate(stream, start=1):
                if not raw.strip():
                    continue
                try:
                    add(raw)
                except (ValueError, TypeError) as exc:
                    raise RuntimeError(
                        f"Trade history line {line_number} is invalid; import refused"
                    ) from exc
    return list(rows.values())


def _backfill_trade_rows(conn, trade_rows: list[tuple[str, dict, str]]) -> int:
    """Add missing legacy trades without duplicating payloads already in Postgres."""
    inserted = 0
    for source_id, payload, created_at in trade_rows:
        encoded = json.dumps(payload, allow_nan=False, separators=(",", ":"))
        already_present = conn.execute(
            "SELECT 1 FROM bot_private.trades WHERE payload=%s::jsonb LIMIT 1",
            (encoded,),
        ).fetchone()
        if already_present:
            continue
        result = conn.execute("""
            INSERT INTO bot_private.trades(source_id,payload,created_at)
            VALUES(%s,%s::jsonb,%s)
            ON CONFLICT(source_id) DO NOTHING
            RETURNING id
        """, (source_id, encoded, created_at)).fetchone()
        inserted += int(result is not None)
    return inserted

def _conninfo_from_url(value: str) -> dict:
    """Parse PostgreSQL URIs without libpq's locale-dependent URI decoding."""
    value = value.strip()
    if value.lower().startswith(("postgresql://", "postgres://")):
        parsed = urlsplit(value)
        if not parsed.hostname or parsed.username is None or parsed.password is None:
            raise ValueError("DATABASE_URL must be a complete PostgreSQL connection URI")
        if parsed.fragment:
            raise ValueError("DATABASE_URL contains an unescaped reserved character; percent-encode the password")
        try:
            port = parsed.port or 5432
            conninfo = {
                "host": parsed.hostname,
                "port": str(port),
                "dbname": unquote(parsed.path.lstrip("/"), encoding="utf-8", errors="strict"),
                "user": unquote(parsed.username, encoding="utf-8", errors="strict"),
                "password": unquote(parsed.password, encoding="utf-8", errors="strict"),
            }
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValueError("DATABASE_URL contains malformed URI encoding") from exc
        conninfo.update(dict(parse_qsl(parsed.query, keep_blank_values=True)))
        return conninfo
    return conninfo_to_dict(value)


class PostgresStateStore:
    SCHEMA_VERSION = 1
    ORDER_TRANSITIONS = {
        "PENDING": {"SUBMITTED", "UNKNOWN", "REJECTED"},
        "SUBMITTED": {"UNKNOWN", "OPEN", "PARTIALLY_FILLED", "PARTIAL_CLOSED", "FILLED", "CANCELED", "REJECTED", "EXPIRED"},
        "UNKNOWN": {"UNKNOWN", "OPEN", "PARTIALLY_FILLED", "PARTIAL_CLOSED", "FILLED", "CANCELED", "REJECTED", "EXPIRED"},
        "OPEN": {"UNKNOWN", "OPEN", "PARTIALLY_FILLED", "PARTIAL_CLOSED", "FILLED", "CANCELED", "REJECTED", "EXPIRED"},
        "PARTIALLY_FILLED": {"UNKNOWN", "PARTIALLY_FILLED", "PARTIAL_CLOSED", "FILLED", "CANCELED", "REJECTED", "EXPIRED"},
    }
    TERMINAL = {"FILLED", "PARTIAL_CLOSED", "CANCELED", "REJECTED", "EXPIRED"}
    S = "bot_private"

    def __init__(self, database_url: str, *, require_import: bool = True):
        if sql is None:
            raise RuntimeError("psycopg is required to connect to Postgres. Install psycopg[binary,pool].")
        if not database_url:
            raise ValueError("DATABASE_URL is required")
        conninfo = _conninfo_from_url(database_url)
        if str(conninfo.get("port", "5432")) == "6543":
            raise ValueError("Supabase transaction pooler is not supported; use direct or session mode")
        conninfo.setdefault("sslmode", "require")
        self._pool = ConnectionPool(
            conninfo=make_conninfo(**conninfo),
            min_size=1,
            max_size=4,
            timeout=10,
            kwargs={"row_factory": dict_row, "connect_timeout": 10},
            open=True,
        )
        if not require_import:
            self._initialize()
        if require_import:
            with self._pool.connection() as conn:
                marker = conn.execute(
                    "SELECT 1 FROM bot_private.storage_migrations WHERE id=1"
                ).fetchone()
            if marker is None:
                self.close()
                raise RuntimeError(
                    "Supabase has no verified SQLite import marker; refusing to start the bot"
                )
            with self._pool.connection() as conn:
                upgraded = conn.execute(
                    "SELECT to_regclass('bot_private.order_dispatches') IS NOT NULL "
                    "AND to_regclass('bot_private.dashboard_sessions') IS NOT NULL AS ready"
                ).fetchone()["ready"]
            if not upgraded:
                self._initialize()

    def close(self):
        self._pool.close()

    def _initialize(self):
        # Private schema avoids accidental exposure through Supabase's default Data API schema.
        with self._pool.connection() as conn, conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(hashtext('trading_lab_schema'))")
            conn.execute("CREATE SCHEMA IF NOT EXISTS bot_private")
            schema_sql = """
                CREATE TABLE IF NOT EXISTS bot_private.schema_migrations (
                    version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL,
                    description TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS bot_private.dashboard_sessions (
                    digest TEXT PRIMARY KEY, role TEXT NOT NULL CHECK (role IN ('operator','viewer')),
                    actor TEXT NOT NULL, idle_expires BIGINT NOT NULL, absolute_expires BIGINT NOT NULL,
                    revoked_at BIGINT, binding TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS bot_private.state (
                    key TEXT PRIMARY KEY, value_json JSONB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS bot_private.positions (
                    symbol TEXT PRIMARY KEY, value_json JSONB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS bot_private.order_intents (
                    client_order_id TEXT PRIMARY KEY, symbol TEXT NOT NULL, side TEXT NOT NULL,
                    amount TEXT NOT NULL, state TEXT NOT NULL, exchange_order_id TEXT,
                    filled TEXT NOT NULL DEFAULT '0', average TEXT, request_json JSONB NOT NULL,
                    response_json JSONB, applied BOOLEAN NOT NULL DEFAULT FALSE,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS order_intents_state_created_idx
                    ON bot_private.order_intents (state, created_at);
                CREATE TABLE IF NOT EXISTS bot_private.order_dispatches (
                    attempt_id TEXT PRIMARY KEY, client_order_id TEXT NOT NULL
                        REFERENCES bot_private.order_intents(client_order_id),
                    state TEXT NOT NULL CHECK (state IN ('PENDING','UNCERTAIN','NO_FILL','ACK')),
                    exchange_order_id TEXT
                );
                CREATE INDEX IF NOT EXISTS order_dispatches_parent_idx
                    ON bot_private.order_dispatches(client_order_id);
                CREATE TABLE IF NOT EXISTS bot_private.audit_events (
                    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                    event_type TEXT NOT NULL, details_json JSONB NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS audit_events_type_id_idx
                    ON bot_private.audit_events (event_type, id DESC);
                CREATE TABLE IF NOT EXISTS bot_private.trades (
                    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                    source_id TEXT NOT NULL UNIQUE, payload JSONB NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS bot_private.live_manual_orders (
                    client_order_id TEXT PRIMARY KEY, symbol TEXT NOT NULL, side TEXT NOT NULL,
                    amount TEXT NOT NULL, state TEXT NOT NULL, exchange_order_id TEXT,
                    filled TEXT NOT NULL DEFAULT '0', average TEXT, request_json JSONB NOT NULL,
                    response_json JSONB, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS live_manual_orders_created_idx
                    ON bot_private.live_manual_orders(created_at DESC);
                CREATE TABLE IF NOT EXISTS bot_private.live_manual_events (
                    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                    event_type TEXT NOT NULL, details_json JSONB NOT NULL, created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS bot_private.live_manual_state (
                    key TEXT PRIMARY KEY, value_json JSONB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS bot_private.storage_migrations (
                    id INTEGER PRIMARY KEY CHECK (id=1),
                    source_sha256 TEXT NOT NULL, counts_json JSONB NOT NULL,
                    completed_at TEXT NOT NULL
                );
            """
            for statement in schema_sql.split(";"):
                if statement.strip():
                    conn.execute(statement)

    @classmethod
    def migrate_from_sqlite(cls, database_url: str, sqlite_path: str | Path, trades_path: str | Path):
        """Back up and import the stopped SQLite store plus JSONL trade history atomically."""
        source = Path(sqlite_path)
        # Repeated deploys must not create backups or re-import once cutover succeeded.
        conninfo = _conninfo_from_url(database_url)
        if str(conninfo.get("port", "5432")) == "6543":
            raise ValueError("Supabase transaction pooler is not supported; use direct or session mode")
        conninfo.setdefault("sslmode", "require")
        check_pool = ConnectionPool(
            conninfo=make_conninfo(**conninfo), min_size=1, max_size=1,
            timeout=10, kwargs={"row_factory": dict_row, "connect_timeout": 10},
            open=True,
        )
        try:
            with check_pool.connection() as conn:
                exists = conn.execute(
                    "SELECT to_regclass('bot_private.storage_migrations') AS table_name"
                ).fetchone()["table_name"]
                marker = (
                    conn.execute(
                        "SELECT counts_json FROM bot_private.storage_migrations WHERE id=1"
                    ).fetchone()
                    if exists else None
                )
            if marker:
                # Earlier importer versions copied JSONL but forgot the SQLite
                # trades table. On subsequent starts, safely recover only trade
                # records; never re-import account state, positions, or orders.
                legacy_trades = _trade_payload_rows(source, trades_path) if source.is_file() else []
                recovered = 0
                with check_pool.connection() as conn, conn.transaction():
                    recovered = _backfill_trade_rows(conn, legacy_trades)
                    if recovered:
                        conn.execute("""
                            INSERT INTO bot_private.audit_events(event_type,details_json,created_at)
                            VALUES(%s,%s::jsonb,%s)
                        """, (
                            "legacy_trade_history_recovered",
                            json.dumps({"recovered_trades": recovered}, allow_nan=False),
                            datetime.now(timezone.utc).isoformat(),
                        ))
                return {"status": "already_imported", "counts": marker["counts_json"],
                        "recovered_trades": recovered,
                        "backup": "not required; a verified import marker already exists"}
        finally:
            check_pool.close()
        if not source.is_file():
            raise FileNotFoundError("SQLite source database is missing; import was not attempted")
        # A stable online backup remains on the Railway volume for rollback/audit.
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup = source.with_name(f"{source.stem}_pre_supabase_{stamp}{source.suffix}")
        with closing(sqlite3.connect(source)) as src, closing(sqlite3.connect(backup)) as dst:
            src.backup(dst)
        digest = hashlib.sha256(backup.read_bytes()).hexdigest()

        sqlite_rows = {}
        with closing(sqlite3.connect(backup)) as src:
            src.row_factory = sqlite3.Row
            tables = {r["name"] for r in src.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )}
            required = {"schema_migrations", "state", "positions", "order_intents", "audit_events"}
            if not required.issubset(tables):
                raise RuntimeError("SQLite source schema is incomplete; import refused")
            for table in sorted(required):
                sqlite_rows[table] = [dict(row) for row in src.execute(f"SELECT * FROM {table}")]
            sqlite_rows["order_dispatches"] = []
            if "order_dispatches" in tables:
                sqlite_rows["order_dispatches"] = [dict(row) for row in src.execute(
                    "SELECT attempt_id,client_order_id,state,exchange_order_id FROM order_dispatches"
                )]
            # Trade rows are part of the SQLite schema from newer builds, but
            # are optional for older databases. A second JSONL mirror is merged
            # below and deduplicated by canonical payload.
            sqlite_rows["trades"] = []
            if "trades" in tables:
                sqlite_rows["trades"] = [dict(row) for row in src.execute(
                    "SELECT source_id,payload,created_at FROM trades ORDER BY id"
                )]
            quick = src.execute("PRAGMA quick_check").fetchone()[0]
            if quick != "ok":
                raise RuntimeError("SQLite integrity check failed; import refused")

        trade_rows = _trade_payload_rows(backup, trades_path)

        store = cls(database_url, require_import=False)
        counts = {key: len(rows) for key, rows in sqlite_rows.items()}
        counts["trades"] = len(trade_rows)
        try:
            with store._pool.connection() as conn, conn.transaction():
                marker = conn.execute(
                    "SELECT source_sha256,counts_json FROM bot_private.storage_migrations WHERE id=1"
                ).fetchone()
                if marker:
                    if marker["source_sha256"] != digest:
                        raise RuntimeError("Supabase was already imported from a different SQLite snapshot")
                    recovered = _backfill_trade_rows(conn, trade_rows)
                    if recovered:
                        conn.execute("""
                            INSERT INTO bot_private.audit_events(event_type,details_json,created_at)
                            VALUES(%s,%s::jsonb,%s)
                        """, (
                            "legacy_trade_history_recovered",
                            json.dumps({"recovered_trades": recovered}, allow_nan=False),
                            cls._now(),
                        ))
                    return {"status": "already_imported", "counts": marker["counts_json"],
                            "recovered_trades": recovered, "backup": str(backup)}

                existing = conn.execute("""
                    SELECT
                      (SELECT COUNT(*) FROM bot_private.schema_migrations) +
                      (SELECT COUNT(*) FROM bot_private.state) +
                      (SELECT COUNT(*) FROM bot_private.positions) +
                      (SELECT COUNT(*) FROM bot_private.order_intents) +
                      (SELECT COUNT(*) FROM bot_private.order_dispatches) +
                      (SELECT COUNT(*) FROM bot_private.audit_events) +
                      (SELECT COUNT(*) FROM bot_private.trades) +
                      (SELECT COUNT(*) FROM bot_private.storage_migrations) AS n
                """).fetchone()["n"]
                if existing:
                    raise RuntimeError("Supabase has unmarked data; refusing to merge or overwrite it")

                _executemany(conn,
                    "INSERT INTO bot_private.schema_migrations(version,applied_at,description) VALUES(%s,%s,%s)",
                    [(row["version"], row["applied_at"], row["description"])
                     for row in sqlite_rows["schema_migrations"]],
                )
                _executemany(conn,
                    "INSERT INTO bot_private.state(key,value_json) VALUES(%s,%s::jsonb)",
                    [(row["key"], row["value_json"]) for row in sqlite_rows["state"]],
                )
                _executemany(conn,
                    "INSERT INTO bot_private.positions(symbol,value_json) VALUES(%s,%s::jsonb)",
                    [(row["symbol"], row["value_json"]) for row in sqlite_rows["positions"]],
                )
                _executemany(conn,"""
                    INSERT INTO bot_private.order_intents
                    (client_order_id,symbol,side,amount,state,exchange_order_id,filled,average,
                     request_json,response_json,applied,created_at,updated_at)
                    VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s,%s,%s)
                """, [(row["client_order_id"], row["symbol"], row["side"], row["amount"],
                       row["state"], row["exchange_order_id"], row["filled"], row["average"],
                       row["request_json"], row["response_json"], bool(row["applied"]),
                       row["created_at"], row["updated_at"])
                      for row in sqlite_rows["order_intents"]])
                _executemany(conn, """
                    INSERT INTO bot_private.order_dispatches(attempt_id,client_order_id,state,exchange_order_id)
                    VALUES(%s,%s,%s,%s)
                """, [(row["attempt_id"], row["client_order_id"], row["state"], row["exchange_order_id"])
                      for row in sqlite_rows["order_dispatches"]])
                _executemany(conn,"""
                    INSERT INTO bot_private.audit_events(id,event_type,details_json,created_at)
                    VALUES(%s,%s,%s::jsonb,%s)
                """, [(row["id"], row["event_type"], row["details_json"], row["created_at"])
                      for row in sqlite_rows["audit_events"]])
                _executemany(conn,"""
                    INSERT INTO bot_private.trades(source_id,payload,created_at)
                    VALUES(%s,%s,%s)
                """, [(source_id, Jsonb(payload), created_at)
                      for source_id, payload, created_at in trade_rows])

                expected = {
                    "schema_migrations": counts["schema_migrations"],
                    "state": counts["state"],
                    "positions": counts["positions"],
                    "order_intents": counts["order_intents"],
                    "order_dispatches": counts["order_dispatches"],
                    "audit_events": counts["audit_events"],
                    "trades": counts["trades"],
                }
                actual = {}
                for table in expected:
                    actual[table] = conn.execute(
                        sql.SQL("SELECT COUNT(*) AS n FROM bot_private.{}").format(
                            sql.Identifier(table)
                        )
                    ).fetchone()["n"]
                if actual != expected:
                    raise RuntimeError("Imported row counts did not match source; transaction aborted")
                conn.execute("""
                    SELECT setval(pg_get_serial_sequence('bot_private.audit_events','id'),
                                  GREATEST(COALESCE((SELECT MAX(id) FROM bot_private.audit_events),1),1),
                                  EXISTS(SELECT 1 FROM bot_private.audit_events))
                """)
                conn.execute("""
                    SELECT setval(pg_get_serial_sequence('bot_private.trades','id'),
                                  GREATEST(COALESCE((SELECT MAX(id) FROM bot_private.trades),1),1),
                                  EXISTS(SELECT 1 FROM bot_private.trades))
                """)
                conn.execute("""
                    INSERT INTO bot_private.storage_migrations(id,source_sha256,counts_json,completed_at)
                    VALUES(1,%s,%s,%s)
                """, (digest, Jsonb(counts), cls._now()))
            return {"status": "imported", "counts": counts, "backup": str(backup)}
        finally:
            store.close()

    @staticmethod
    def _now():
        return datetime.now(timezone.utc).isoformat()

    def get_schema_version(self):
        with self._pool.connection() as conn:
            row = conn.execute("SELECT MAX(version) AS version FROM bot_private.schema_migrations").fetchone()
            return int(row["version"] or 0)

    def quick_check(self):
        with self._pool.connection() as conn:
            conn.execute("SELECT 1")
        return "ok"


    def issue_dashboard_session(self, digest, role, actor, now, idle_expires, absolute_expires, binding):
        with self._pool.connection() as conn, conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(862341250)")
            conn.execute("DELETE FROM bot_private.dashboard_sessions WHERE revoked_at IS NOT NULL OR idle_expires<=%s "
                         "OR absolute_expires<=%s", (now, now))
            count = conn.execute("SELECT COUNT(*) AS count FROM bot_private.dashboard_sessions").fetchone()
            if count["count"] >= 10000:
                raise ValueError("Dashboard session capacity reached")
            conn.execute("INSERT INTO bot_private.dashboard_sessions(digest,role,actor,idle_expires,absolute_expires,binding) "
                         "VALUES(%s,%s,%s,%s,%s,%s)", (digest, role, actor, idle_expires, absolute_expires, binding))

    def lookup_dashboard_session(self, digest, now, idle_expires=None):
        with self._pool.connection() as conn, conn.transaction():
            valid = "digest=%s AND revoked_at IS NULL AND idle_expires>%s AND absolute_expires>%s"
            fields = "role,actor,idle_expires,absolute_expires,binding"
            if idle_expires is None:
                row = conn.execute("SELECT " + fields + " FROM bot_private.dashboard_sessions WHERE " + valid,
                                   (digest, now, now)).fetchone()
            else:
                row = conn.execute("UPDATE bot_private.dashboard_sessions SET idle_expires=LEAST(absolute_expires,%s) WHERE "
                                   + valid + " RETURNING " + fields,
                                   (idle_expires, digest, now, now)).fetchone()
            return dict(row) if row else None

    def revoke_dashboard_session(self, digest, now):
        with self._pool.connection() as conn, conn.transaction():
            conn.execute("UPDATE bot_private.dashboard_sessions SET revoked_at=%s WHERE digest=%s", (now, digest))

    def read_state(self, key):
        with self._pool.connection() as conn:
            row = conn.execute("SELECT value_json FROM bot_private.state WHERE key=%s", (key,)).fetchone()
            return row["value_json"] if row else None

    def write_state(self, key, value):
        encoded = json.dumps(value, allow_nan=False, separators=(",", ":"))
        with self._pool.connection() as conn, conn.transaction():
            conn.execute("""
                INSERT INTO bot_private.state(key,value_json) VALUES(%s,%s::jsonb)
                ON CONFLICT(key) DO UPDATE SET value_json=EXCLUDED.value_json
            """, (key, encoded))

    def review_demo_asset_balance(self, *, asset, expected_baseline, new_baseline, details):
        """Atomically save an operator-reviewed Demo baseline and its audit event."""
        if not isinstance(asset, str) or not asset.isalnum() or not isinstance(expected_baseline, dict) or not isinstance(details, dict):
            raise ValueError("Invalid Demo balance review")
        encoded_details = json.dumps(details, allow_nan=False, separators=(",", ":"))
        with self._pool.connection() as conn, conn.transaction():
            row = conn.execute(
                "SELECT value_json FROM bot_private.state WHERE key='baseline_asset_balances' FOR UPDATE"
            ).fetchone()
            current = row["value_json"] if row else None
            if current != expected_baseline:
                return False
            current = dict(current)
            current[asset] = str(new_baseline)
            conn.execute(
                "UPDATE bot_private.state SET value_json=%s::jsonb WHERE key='baseline_asset_balances'",
                (json.dumps(current, allow_nan=False, separators=(",", ":")),),
            )
            conn.execute(
                "INSERT INTO bot_private.audit_events(event_type,details_json,created_at) VALUES(%s,%s::jsonb,%s)",
                ("demo_asset_balance_rebased_after_review", encoded_details, self._now()),
            )
            return True

    def reconcile_verified_asset_fee(self, *, asset, expected_baseline, new_baseline,
                                     position_symbol=None, expected_position_amount=None,
                                     updated_position=None, details):
        """Atomically apply a fill-verified third-asset fee to baseline/position state."""
        if not isinstance(asset, str) or not asset.isalnum() or not isinstance(details, dict):
            raise ValueError("Invalid verified fee reconciliation")
        with self._pool.connection() as conn, conn.transaction():
            row = conn.execute(
                "SELECT value_json FROM bot_private.state WHERE key='baseline_asset_balances' FOR UPDATE"
            ).fetchone()
            baseline = row["value_json"] if row else None
            if not isinstance(baseline, dict) or str(baseline.get(asset)) != str(expected_baseline):
                return False
            baseline[asset] = str(new_baseline)
            if position_symbol is not None:
                if (not isinstance(updated_position, dict) or expected_position_amount is None):
                    return False
                position_row = conn.execute(
                    "SELECT value_json FROM bot_private.positions WHERE symbol=%s FOR UPDATE",
                    (position_symbol,),
                ).fetchone()
                position = position_row["value_json"] if position_row else None
                if not isinstance(position, dict) or str(position.get("amount")) != str(expected_position_amount):
                    return False
                conn.execute(
                    "UPDATE bot_private.positions SET value_json=%s::jsonb WHERE symbol=%s",
                    (json.dumps(updated_position, allow_nan=False, separators=(",", ":")), position_symbol),
                )
            conn.execute(
                "UPDATE bot_private.state SET value_json=%s::jsonb WHERE key='baseline_asset_balances'",
                (json.dumps(baseline, allow_nan=False, separators=(",", ":")),),
            )
            conn.execute(
                "INSERT INTO bot_private.audit_events(event_type,details_json,created_at) VALUES(%s,%s::jsonb,%s)",
                ("verified_asset_fee_reconciled", json.dumps(details, allow_nan=False, separators=(",", ":")), self._now()),
            )
        return True

    def read_positions(self):
        with self._pool.connection() as conn:
            rows = conn.execute("SELECT symbol,value_json FROM bot_private.positions ORDER BY symbol").fetchall()
            return {r["symbol"]: r["value_json"] for r in rows}

    def write_positions(self, positions):
        encoded = [(symbol, json.dumps(value, allow_nan=False, separators=(",", ":")))
                   for symbol, value in positions.items()]
        with self._pool.connection() as conn, conn.transaction():
            conn.execute("DELETE FROM bot_private.positions")
            for symbol, value in encoded:
                conn.execute("INSERT INTO bot_private.positions(symbol,value_json) VALUES(%s,%s::jsonb)",
                             (symbol, value))

    def create_order_intent(self, client_order_id, symbol, side, amount, request):
        details = {"symbol": symbol, "side": side.lower(), "amount": str(amount), "state": "PENDING",
                   "source": request.get("source", "unknown") if isinstance(request, dict) else "unknown"}
        with self._pool.connection() as conn, conn.transaction():
            conn.execute("""
                INSERT INTO bot_private.order_intents(client_order_id,symbol,side,amount,state,request_json,created_at,updated_at)
                VALUES(%s,%s,%s,%s,'PENDING',%s,%s,%s)
            """, (client_order_id, symbol, side.upper(), str(amount),
                  Jsonb(request), self._now(), self._now()))
            conn.execute("INSERT INTO bot_private.order_dispatches(attempt_id,client_order_id,state) VALUES(%s,%s,'PENDING')",
                         (client_order_id, client_order_id))
            conn.execute("INSERT INTO bot_private.audit_events(event_type,details_json,created_at) VALUES(%s,%s,%s)",
                         ("order_status", Jsonb(details), self._now()))

    def list_order_dispatches(self, client_order_id):
        with self._pool.connection() as conn:
            rows = conn.execute("SELECT * FROM bot_private.order_dispatches WHERE client_order_id=%s ORDER BY attempt_id",
                                (client_order_id,)).fetchall()
            return [dict(row) for row in rows]

    def claim_order_dispatch(self, client_order_id, attempt_id):
        """Cross the irreversible send boundary once, before network I/O."""
        with self._pool.connection() as conn, conn.transaction():
            order = conn.execute("SELECT state FROM bot_private.order_intents WHERE client_order_id=%s FOR UPDATE",
                                 (client_order_id,)).fetchone()
            if order is None or order["state"] != "SUBMITTED":
                raise ValueError("Only an active intent may dispatch")
            rows = conn.execute("SELECT attempt_id,state FROM bot_private.order_dispatches WHERE client_order_id=%s",
                                (client_order_id,)).fetchall()
            if not rows or any(row["state"] != ("PENDING" if row["attempt_id"] == attempt_id else "NO_FILL")
                               for row in rows):
                raise ValueError("Order attempt is already claimed or earlier outcome is unresolved")
            conn.execute("INSERT INTO bot_private.order_dispatches(attempt_id,client_order_id,state) VALUES(%s,%s,'PENDING') "
                         "ON CONFLICT(attempt_id) DO NOTHING", (attempt_id, client_order_id))
            cursor = conn.execute("UPDATE bot_private.order_dispatches SET state='UNCERTAIN' WHERE attempt_id=%s "
                                  "AND client_order_id=%s AND state='PENDING'", (attempt_id, client_order_id))
            if cursor.rowcount != 1:
                raise ValueError("Order attempt could not be claimed")

    def resolve_order_dispatch(self, client_order_id, attempt_id, *, zero_fill, exchange_order_id=None):
        """Save affirmative venue evidence before a replacement can be sent."""
        with self._pool.connection() as conn, conn.transaction():
            cursor = conn.execute("UPDATE bot_private.order_dispatches SET state=%s,exchange_order_id=COALESCE(%s,exchange_order_id) "
                                  "WHERE attempt_id=%s AND client_order_id=%s AND state IN ('UNCERTAIN','ACK') "
                                  "AND (exchange_order_id IS NULL OR %s::text IS NULL OR exchange_order_id=%s)",
                                  ("NO_FILL" if zero_fill else "ACK", exchange_order_id, attempt_id, client_order_id,
                                   exchange_order_id, exchange_order_id))
            if cursor.rowcount != 1:
                raise ValueError("Order attempt is missing or venue identity conflicts")


    @staticmethod
    def _live_manual_order_transitions():
        return {
            "PENDING": {"SUBMITTED", "UNKNOWN", "OPEN", "PARTIALLY_FILLED", "FILLED", "CANCELED", "EXPIRED", "REJECTED"},
            "SUBMITTED": {"UNKNOWN", "OPEN", "PARTIALLY_FILLED", "FILLED", "CANCELED", "EXPIRED", "REJECTED"},
            "UNKNOWN": {"UNKNOWN", "OPEN", "PARTIALLY_FILLED", "FILLED", "CANCELED", "EXPIRED", "REJECTED"},
            "OPEN": {"UNKNOWN", "OPEN", "PARTIALLY_FILLED", "FILLED", "CANCELED", "EXPIRED", "REJECTED"},
            "PARTIALLY_FILLED": {"UNKNOWN", "PARTIALLY_FILLED", "FILLED", "CANCELED", "EXPIRED", "REJECTED"},
            "FILLED": {"FILLED"}, "CANCELED": {"CANCELED"},
            "EXPIRED": {"EXPIRED"}, "REJECTED": {"REJECTED"},
        }

    def create_live_manual_order_intent(self, client_order_id, symbol, side, amount, request):
        now = self._now()
        with self._pool.connection() as conn, conn.transaction():
            conn.execute("""
                INSERT INTO bot_private.live_manual_orders
                  (client_order_id,symbol,side,amount,state,request_json,created_at,updated_at)
                VALUES(%s,%s,%s,%s,'PENDING',%s,%s,%s)
            """, (client_order_id, symbol, side.upper(), str(amount), Jsonb(request), now, now))
        self.append_live_manual_event("order_intent_created", {
            "client_order_id": client_order_id, "symbol": symbol,
            "side": side.lower(), "state": "PENDING",
        })

    def update_live_manual_order(self, client_order_id, state, *, exchange_order_id=None,
                                 filled=None, average=None, response=None):
        with self._pool.connection() as conn, conn.transaction():
            row = conn.execute(
                "SELECT * FROM bot_private.live_manual_orders WHERE client_order_id=%s FOR UPDATE",
                (client_order_id,),
            ).fetchone()
            if not row or state not in self._live_manual_order_transitions().get(row["state"], set()):
                raise ValueError("Invalid or missing live manual order-state transition")
            conn.execute("""
                UPDATE bot_private.live_manual_orders SET state=%s,
                  exchange_order_id=COALESCE(%s,exchange_order_id),
                  filled=COALESCE(%s,filled), average=COALESCE(%s,average),
                  response_json=COALESCE(%s::jsonb,response_json), updated_at=%s
                WHERE client_order_id=%s
            """, (state, exchange_order_id, str(filled) if filled is not None else None,
                  str(average) if average is not None else None,
                  json.dumps(response, allow_nan=False, separators=(",", ":")) if response is not None else None,
                  self._now(), client_order_id))
        self.append_live_manual_event("order_state_changed", {
            "client_order_id": client_order_id, "symbol": row["symbol"],
            "side": row["side"].lower(), "state": state,
            "filled": str(filled) if filled is not None else row["filled"],
        })

    def get_live_manual_order(self, client_order_id):
        with self._pool.connection() as conn:
            return conn.execute(
                "SELECT * FROM bot_private.live_manual_orders WHERE client_order_id=%s",
                (client_order_id,),
            ).fetchone()

    def list_live_manual_orders(self, limit=100):
        limit = max(1, min(int(limit), 500))
        with self._pool.connection() as conn:
            return conn.execute(
                "SELECT * FROM bot_private.live_manual_orders ORDER BY created_at DESC LIMIT %s",
                (limit,),
            ).fetchall()

    def unresolved_live_manual_orders(self):
        with self._pool.connection() as conn:
            return conn.execute("""
                SELECT * FROM bot_private.live_manual_orders
                WHERE state IN ('PENDING','SUBMITTED','UNKNOWN','OPEN','PARTIALLY_FILLED')
                ORDER BY created_at
            """).fetchall()

    def append_live_manual_event(self, event_type, details):
        with self._pool.connection() as conn, conn.transaction():
            conn.execute(
                "INSERT INTO bot_private.live_manual_events(event_type,details_json,created_at) VALUES(%s,%s::jsonb,%s)",
                (event_type, Jsonb(details), self._now()),
            )

    def list_live_manual_events(self, limit=100):
        limit = max(1, min(int(limit), 500))
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT id,event_type,details_json,created_at FROM bot_private.live_manual_events ORDER BY id DESC LIMIT %s",
                (limit,),
            ).fetchall()
        return [{"id": row["id"], "event_type": row["event_type"],
                 "details": row["details_json"], "created_at": row["created_at"]} for row in rows]

    def read_live_manual_state(self, key):
        with self._pool.connection() as conn:
            row = conn.execute("SELECT value_json FROM bot_private.live_manual_state WHERE key=%s", (key,)).fetchone()
        return row["value_json"] if row else None

    def write_live_manual_state(self, key, value):
        with self._pool.connection() as conn, conn.transaction():
            conn.execute("""
                INSERT INTO bot_private.live_manual_state(key,value_json) VALUES(%s,%s)
                ON CONFLICT(key) DO UPDATE SET value_json=EXCLUDED.value_json
            """, (key, Jsonb(value)))

    def update_order(self, client_order_id, state, *, exchange_order_id=None, filled=None,
                     average=None, response=None, require_idle_dispatches=False):
        with self._pool.connection() as conn, conn.transaction():
            row = conn.execute(
                "SELECT * FROM bot_private.order_intents WHERE client_order_id=%s FOR UPDATE",
                (client_order_id,),
            ).fetchone()
            if not row or state not in self.ORDER_TRANSITIONS.get(row["state"], set()):
                raise ValueError("Invalid or missing order-state transition")
            if require_idle_dispatches:
                active = conn.execute("SELECT 1 FROM bot_private.order_dispatches WHERE client_order_id=%s "
                                      "AND state IN ('UNCERTAIN','ACK') LIMIT 1",
                                      (client_order_id,)).fetchone()
                if active is not None or Decimal(row["filled"]) != 0:
                    raise ValueError("Cannot retire an intent with active dispatches or recorded fills")
            conn.execute("""
                UPDATE bot_private.order_intents SET state=%s,
                  exchange_order_id=COALESCE(%s,exchange_order_id),
                  filled=COALESCE(%s,filled), average=COALESCE(%s,average),
                  response_json=COALESCE(%s::jsonb,response_json), updated_at=%s
                WHERE client_order_id=%s
            """, (state, exchange_order_id, str(filled) if filled is not None else None,
                  str(average) if average is not None else None,
                  json.dumps(response, allow_nan=False) if response is not None else None,
                  self._now(), client_order_id))
            details = {"symbol": row["symbol"], "side": row["side"].lower(),
                       "amount": row["amount"], "state": state}
            request = row.get("request_json") or {}
            details["source"] = request.get("source", "unknown") if isinstance(request, dict) else "unknown"
            if filled is not None:
                details["filled"] = str(filled)
            if average is not None:
                details["average"] = str(average)
            conn.execute("INSERT INTO bot_private.audit_events(event_type,details_json,created_at) VALUES(%s,%s,%s)",
                         ("order_status", Jsonb(details), self._now()))

    def get_order(self, client_order_id):
        with self._pool.connection() as conn:
            return conn.execute(
                "SELECT * FROM bot_private.order_intents WHERE client_order_id=%s",
                (client_order_id,),
            ).fetchone()

    def list_order_intents(self, limit=2000):
        """Return recent order intents for exact audit correlation; never changes state."""
        limit = max(1, min(int(limit), 10000))
        with self._pool.connection() as conn:
            return conn.execute(
                "SELECT * FROM bot_private.order_intents ORDER BY created_at DESC LIMIT %s",
                (limit,),
            ).fetchall()

    def is_known_client_order(self, client_order_id):
        if not client_order_id:
            return False
        with self._pool.connection() as conn:
            return conn.execute(
                "SELECT 1 FROM bot_private.order_intents WHERE client_order_id=%s",
                (client_order_id,),
            ).fetchone() is not None

    def mark_order_applied(self, client_order_id):
        with self._pool.connection() as conn, conn.transaction():
            cur = conn.execute("""
                UPDATE bot_private.order_intents SET applied=TRUE,updated_at=%s
                WHERE client_order_id=%s
                  AND state IN ('FILLED','PARTIAL_CLOSED','CANCELED','REJECTED','EXPIRED')
            """, (self._now(), client_order_id))
            if cur.rowcount != 1:
                raise ValueError("Only terminal orders can be marked applied")

    def unresolved_orders(self):
        with self._pool.connection() as conn:
            return conn.execute("""
                SELECT * FROM bot_private.order_intents
                WHERE state NOT IN ('FILLED','PARTIAL_CLOSED','CANCELED','REJECTED','EXPIRED')
                   OR applied=FALSE ORDER BY created_at
            """).fetchall()

    def append_event(self, event_type, details):
        encoded = json.dumps(details, allow_nan=False, separators=(",", ":"))
        with self._pool.connection() as conn, conn.transaction():
            conn.execute(
                "INSERT INTO bot_private.audit_events(event_type,details_json,created_at) VALUES(%s,%s::jsonb,%s)",
                (event_type, encoded, self._now()),
            )
            if event_type == "market_check":
                conn.execute("""
                    DELETE FROM bot_private.audit_events
                    WHERE event_type='market_check' AND id NOT IN (
                      SELECT id FROM bot_private.audit_events
                      WHERE event_type='market_check' ORDER BY id DESC LIMIT 20000
                    )
                """)

    def list_events(self, limit=100, *, event_type=None, event_types=None, exclude_event_type=None):
        limit = max(1, min(int(limit), 2000))
        with self._pool.connection() as conn:
            if event_types is not None:
                types = sorted({str(item) for item in event_types if item})
                if not types:
                    return []
                rows = conn.execute("""
                    SELECT id,event_type,details_json,created_at FROM bot_private.audit_events
                    WHERE event_type=ANY(%s) ORDER BY id DESC LIMIT %s
                """, (types, limit)).fetchall()
            elif event_type is not None:
                rows = conn.execute("""
                    SELECT id,event_type,details_json,created_at FROM bot_private.audit_events
                    WHERE event_type=%s ORDER BY id DESC LIMIT %s
                """, (event_type, limit)).fetchall()
            elif exclude_event_type is not None:
                rows = conn.execute("""
                    SELECT id,event_type,details_json,created_at FROM bot_private.audit_events
                    WHERE event_type<>%s ORDER BY id DESC LIMIT %s
                """, (exclude_event_type, limit)).fetchall()
            else:
                rows = conn.execute("""
                    SELECT id,event_type,details_json,created_at FROM bot_private.audit_events
                    ORDER BY id DESC LIMIT %s
                """, (limit,)).fetchall()
        return [{"id": r["id"], "event_type": r["event_type"],
                 "details": r["details_json"], "created_at": r["created_at"]} for r in rows]

    
    def create_backup(self, backup_path: str | Path | None = None) -> Path:
        """Export a consistent PostgreSQL snapshot for incident investigation."""
        if backup_path is None:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            backup_path = Path.cwd() / f"bot_state_postgres_backup_{stamp}.json"
        backup_path = Path(backup_path)
        backup_path.parent.mkdir(parents=True, exist_ok=True)
        with self._pool.connection() as conn, conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            snapshot = {}
            for table, order in (
                ("schema_migrations", "version"),
                ("state", "key"),
                ("positions", "symbol"),
                ("order_intents", "created_at"),
                ("order_dispatches", "attempt_id"),
                ("audit_events", "id"),
                ("trades", "id"),
            ):
                snapshot[table] = conn.execute(
                    sql.SQL("SELECT * FROM bot_private.{} ORDER BY {}").format(
                        sql.Identifier(table), sql.Identifier(order)
                    )
                ).fetchall()
        backup_path.write_text(json.dumps(snapshot, indent=2, default=str), encoding="utf-8")
        return backup_path

    def snapshot_and_reset_for_testnet_wipe(self, operator_reason: str, export_path=None) -> dict:
        """Record Testnet reset evidence without deleting authoritative state.

        The legacy name is retained for compatibility. A caller-supplied text
        reason cannot prove that remote orders and positions are absent; local
        intents, positions and baselines therefore remain untouched.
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
            Path(export_path).write_text(json.dumps(export_data, indent=2, default=str), encoding="utf-8")
        with self._pool.connection() as conn, conn.transaction():
            conn.execute(
                "INSERT INTO bot_private.audit_events(event_type,details_json,created_at) VALUES(%s,%s,%s)",
                ("testnet_reset_review_required", Jsonb(export_data), self._now()),
            )
        return export_data

    def append_trade(self, trade):
        payload = json.dumps(trade, allow_nan=False, separators=(",", ":"))
        created_at = str(trade.get("timestamp") or self._now())
        source_id = "runtime:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()
        with self._pool.connection() as conn, conn.transaction():
            conn.execute("""
                INSERT INTO bot_private.trades(source_id,payload,created_at) VALUES(%s,%s::jsonb,%s)
                ON CONFLICT(source_id) DO NOTHING
            """, (source_id, payload, created_at))

    def list_trades(self, limit=5000):
        limit = max(1, min(int(limit), 20000))
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT payload FROM bot_private.trades ORDER BY id DESC LIMIT %s", (limit,)
            ).fetchall()
        return [r["payload"] for r in reversed(rows)]

    def update_trade_by_order_id(self, order_id: str, symbol: str, trade: dict) -> bool:
        """Atomically replace one uniquely matched durable trade record."""
        payload = json.dumps(trade, allow_nan=False, separators=(",", ":"))
        source_id = "runtime:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()
        with self._pool.connection() as conn, conn.transaction():
            rows = conn.execute("""
                SELECT id, source_id FROM bot_private.trades
                WHERE payload->>'action'='SELL'
                  AND payload->>'symbol'=%s
                  AND payload->>'order_id'=%s
                FOR UPDATE
            """, (symbol, str(order_id))).fetchall()
            if len(rows) != 1:
                return False
            conn.execute("""
                UPDATE bot_private.trades
                SET source_id=%s, payload=%s::jsonb
                WHERE id=%s
            """, (source_id, payload, rows[0]["id"]))
        return True
