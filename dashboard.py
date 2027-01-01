"""
Web-Based Surveillance & Control Dashboard for the Automated Trading Bot.

Enhanced with:
  - Beginner-Friendly metrics (Total Net Worth, All-Time Profit/Loss in $, Accuracy %)
  - Plain-English status and safety descriptions
  - 24/7 background worker
  - Real-time updates with live market tickers
"""

import os
import json
import time
import asyncio
import logging
import base64
import hmac
import hashlib
import math
import secrets
import re
from urllib.parse import urlsplit
from datetime import datetime, timedelta, timezone
from pathlib import Path
from aiohttp import web
from aiohttp import ClientError
from futures_paper_view import comparison, funding_rebound, read_comparison

from config import BotConfig
from exchange import AccountAccessError, ExchangeConnector
from strategies import get_strategy
from risk_manager import RiskManager, normalize_trade_records
from account_evidence import attribution, origin, recent_buys
from bot_engine import ESTIMATED_TAKER_FEE_RATE, TradingBot
from live_manual import LiveManualDesk

logger = logging.getLogger("bot.dashboard")
_LOGIN_FAILURES: dict[str, list[float]] = {}
_LOGIN_WINDOW_SECONDS = 900
_LOGIN_MAX_FAILURES = 5
_SESSION_COOKIE = "dashboard_session"
_SECURE_SESSION_COOKIE = "__Host-dashboard_session"
_SESSION_TTL_SECONDS = 30 * 60
_SESSION_ABSOLUTE_TTL_SECONDS = 12 * 60 * 60
_DASHBOARD_SESSIONS: dict[str, tuple[str, str, int, int]] = {}
DASHBOARD_AUDIT_EVENT_TYPES = {
    "dashboard_login_success", "dashboard_login_failed", "dashboard_login_throttled",
    "dashboard_logout", "dashboard_action", "dashboard_page_view", "dashboard_access_denied",
}


LOGIN_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Operator Login · Trading Lab</title>
  <link rel="stylesheet" href="/assets/app.css?v=m8">
  <script src="/assets/app.js?v=m8" defer></script>
</head>
<body>
<nav>
  <div class="nav-inner">
    <span class="brand">TRADING LAB</span>
    <button class="theme-toggle" type="button" data-theme-toggle aria-label="Switch to dark mode"><span aria-hidden="true">◐</span><span data-theme-label>Dark mode</span></button>
  </div>
</nav>
<main class="container" style="max-width: 480px; margin-top: 40px;">
  <div class="card login-card" style="padding: 28px;">
    <div class="eyebrow" style="margin-bottom: 6px;">Secure Access</div>
    <h1 style="font-size: 24px; margin-bottom: 12px;">Sign in to Trading Lab</h1>
    <p class="intro" style="font-size: 13px; margin-bottom: 20px;">
      Sign in with the admin token or the read-only viewer token.
    </p>
    <form method="POST" action="/api/login" id="login-form">
      <div style="margin-bottom: 16px;">
        <label for="token-input" style="display: block; font-size: 12px; color: var(--muted); margin-bottom: 6px; font-weight: 600;">ACCESS TOKEN</label>
        <input type="password" id="token-input" name="token" required autofocus autocomplete="current-password" placeholder="Enter your access token" style="width: 100%; box-sizing: border-box; padding: 10px 12px; font-size: 14px; background: var(--soft); border: 1px solid var(--line); border-radius: 6px; color: var(--ink);">
      </div>
      <button type="submit" class="button" style="width: 100%; justify-content: center; padding: 11px;">Enter Dashboard</button>
      <div id="login-error" class="help error-text" style="margin-top: 10px; text-align: center;"><!--LOGIN_ERROR--></div>
    </form>
  </div>
</main>
</body>
</html>
"""


def _nonce_html(html: str, nonce: str) -> str:
    """Attach the per-response CSP nonce to scripts, including inline page code."""
    return re.sub(r"<script(?=\s|>)", f'<script nonce="{nonce}"', html, flags=re.IGNORECASE)


def _apply_security_headers(response, request, nonce: str):
    """Set consistent browser protections on public and authenticated responses."""
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Permitted-Cross-Domain-Policies"] = "none"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        f"script-src 'self' 'nonce-{nonce}'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; font-src 'self' data:; "
        "connect-src 'self'; object-src 'none'; base-uri 'self'; "
        "frame-ancestors 'none'; form-action 'self'"
    )
    forwarded_proto = request.headers.get("X-Forwarded-Proto", "").split(",", 1)[0].strip().lower()
    if forwarded_proto == "https" or request.scheme == "https":
        # Do not include subdomains: Railway's shared domain is not ours to HSTS-pin.
        response.headers["Strict-Transport-Security"] = "max-age=31536000"


def _session_digest(session_id: str) -> str:
    return hashlib.sha256(session_id.encode("ascii", errors="ignore")).hexdigest()


def _issue_dashboard_session(role: str, actor_id: str | None = None, *, now: int | None = None) -> str:
    if role not in {"operator", "viewer"}:
        raise ValueError("Unsupported dashboard role")
    current = int(time.time()) if now is None else int(now)
    for old_id, (_, _, idle_expiry, absolute_expiry) in list(_DASHBOARD_SESSIONS.items()):
        if idle_expiry <= current or absolute_expiry <= current:
            _DASHBOARD_SESSIONS.pop(old_id, None)
    # One deployment replica is configured. Keeping only a bounded number of
    # short sessions prevents accidental memory growth and fails closed.
    if len(_DASHBOARD_SESSIONS) >= 10_000:
        raise ValueError("Dashboard session capacity reached")
    session_id = secrets.token_urlsafe(32)
    _DASHBOARD_SESSIONS[_session_digest(session_id)] = (
        role,
        str(actor_id or role)[:48],
        current + _SESSION_TTL_SECONDS,
        current + _SESSION_ABSOLUTE_TTL_SECONDS,
    )
    return session_id


def _dashboard_session_role(cookie_value: str, *, now: int | None = None) -> str | None:
    if not isinstance(cookie_value, str) or len(cookie_value) > 128:
        return None
    current = int(time.time()) if now is None else int(now)
    entry = _DASHBOARD_SESSIONS.get(_session_digest(cookie_value))
    if entry is None:
        return None
    role, actor_id, idle_expires, absolute_expires = entry
    if idle_expires <= current or absolute_expires <= current:
        _DASHBOARD_SESSIONS.pop(_session_digest(cookie_value), None)
        return None
    # Keep actively used dashboards signed in, while bounding a stolen cookie's
    # lifetime even if requests continue. The browser cookie itself remains
    # session-only and is discarded when the browser session ends.
    _DASHBOARD_SESSIONS[_session_digest(cookie_value)] = (
        role,
        actor_id,
        min(current + _SESSION_TTL_SECONDS, absolute_expires),
        absolute_expires,
    )
    return role if role in {"operator", "viewer"} else None


def _dashboard_session_actor(cookie_value: str, *, now: int | None = None) -> str | None:
    if not isinstance(cookie_value, str) or len(cookie_value) > 128:
        return None
    current = int(time.time()) if now is None else int(now)
    entry = _DASHBOARD_SESSIONS.get(_session_digest(cookie_value))
    if entry is None or entry[2] <= current or entry[3] <= current:
        return None
    return entry[1]


def _revoke_dashboard_session(session_id: str) -> None:
    if session_id:
        _DASHBOARD_SESSIONS.pop(_session_digest(session_id), None)


def _request_is_secure(request) -> bool:
    forwarded_proto = request.headers.get("X-Forwarded-Proto", "").split(",", 1)[0].strip().lower()
    return forwarded_proto == "https" or request.scheme == "https"


def _session_cookie_name(request) -> str:
    # __Host cookies require Secure + Path=/ and cannot be set for local HTTP.
    return _SECURE_SESSION_COOKIE if _request_is_secure(request) else _SESSION_COOKIE


def _request_session_id(request) -> str:
    return request.cookies.get(_session_cookie_name(request), "")


def _provided_dashboard_token(request) -> str:
    header_token = request.headers.get("X-Dashboard-Token", "").strip()
    if header_token:
        return header_token
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        return auth_header[7:].strip()
    if auth_header.startswith("Basic "):
        try:
            decoded = base64.b64decode(auth_header[6:].strip(), validate=True).decode("utf-8")
            return decoded.split(":", 1)[1] if ":" in decoded else decoded
        except (ValueError, UnicodeDecodeError):
            return ""
    return ""


def _dashboard_role(request) -> str | None:
    role = _dashboard_session_role(_request_session_id(request))
    if role:
        return role
    presented = _provided_dashboard_token(request)
    return _role_for_access_token(presented)


def _role_for_access_token(presented: str) -> str | None:
    """Resolve distinct access tokens; reject any token shared across roles."""
    if not presented:
        return None
    matches = [role for role, token, _actor in _configured_access_credentials() if token and hmac.compare_digest(presented, token)]
    # Ambiguous credentials are unsafe: a viewer token must never inherit a
    # higher role because it happens to equal another configured token.
    return matches[0] if len(matches) == 1 else None


def _configured_access_credentials() -> list[tuple[str, str, str]]:
    configured = [
        ("operator", os.getenv("DASHBOARD_TOKEN", ""), "owner"),
        ("viewer", os.getenv("DASHBOARD_VIEWER_TOKEN", ""), "viewer-shared"),
    ]
    prefix = "DASHBOARD_VIEWER_TOKEN_"
    for name, value in os.environ.items():
        if name.startswith(prefix) and value:
            viewer_name = name[len(prefix):]
            if re.fullmatch(r"[A-Za-z0-9_-]{1,32}", viewer_name):
                configured.append(("viewer", value, f"viewer:{viewer_name.lower()}"))
    return configured


def _actor_for_access_token(presented: str) -> str | None:
    if not presented:
        return None
    matches = [actor for _role, token, actor in _configured_access_credentials() if token and hmac.compare_digest(presented, token)]
    return matches[0] if len(matches) == 1 else None


def _is_live_access_path(path: str) -> bool:
    return path == "/live" or path.startswith("/live/") or path.startswith("/api/live/")


def _append_dashboard_audit(request, event_type: str, details: dict) -> None:
    """Persist compact access audit data without request bodies or credentials."""
    try:
        bot = request.app.get("bot") if hasattr(request.app, "get") else None
        if bot is None:
            return
        store = bot.risk_manager.store
        store.append_event(event_type, details)
    except Exception:
        # Security events also go to process logs if the durable event store is
        # unavailable. Never include tokens, cookies, bodies, or query strings.
        logger.exception("Dashboard security audit persistence failed (%s)", event_type)


def _dashboard_actor_details(request, role: str | None = None) -> dict:
    session_id = _request_session_id(request)
    actor_id = _dashboard_session_actor(session_id) if session_id else _actor_for_access_token(_provided_dashboard_token(request))
    return {
        "actor_role": role or request.get("dashboard_role") or "anonymous",
        "actor_id": actor_id or "anonymous",
        "session_ref": _session_digest(session_id)[:16] if session_id else "header-auth",
        "client_ip": str(getattr(request, "remote", None) or "unknown")[:64],
        "user_agent": str(request.headers.get("User-Agent", ""))[:256],
    }


def verify_token(request, token: str) -> bool:
    """Compatibility helper for configured role tokens and server sessions."""
    if not token:
        return False
    role = _dashboard_role(request)
    if role:
        return any(
            configured_role == role and configured and hmac.compare_digest(configured, token)
            for configured_role, configured, _actor in _configured_access_credentials()
        )
    presented = _provided_dashboard_token(request)
    return bool(presented and hmac.compare_digest(presented, token))


def _is_same_origin(request) -> bool:
    origin = request.headers.get("Origin", "")
    referer = request.headers.get("Referer", "")
    submitted = origin or referer
    if not submitted:
        return False

    def normalized(value: str, *, allow_path: bool = False) -> tuple[str, str] | None:
        try:
            parsed = urlsplit(value)
            if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
                return None
            if parsed.username or parsed.password or parsed.fragment:
                return None
            if not allow_path and (parsed.path not in {"", "/"} or parsed.query):
                return None
            scheme = parsed.scheme.lower()
            port = parsed.port
            host = parsed.hostname.lower()
            authority = host if port is None or (scheme, port) in {("http", 80), ("https", 443)} else f"{host}:{port}"
            return scheme, authority
        except (ValueError, TypeError):
            return None

    forwarded_proto = request.headers.get("X-Forwarded-Proto", "").split(",", 1)[0].strip().lower()
    scheme = forwarded_proto if forwarded_proto in {"http", "https"} else request.scheme
    expected = {normalized(f"{scheme}://{request.host}")}

    # Railway terminates TLS at its proxy. Its public hostname is the canonical
    # HTTPS origin even when the application sees an internal host or port.
    railway_domain = os.getenv("RAILWAY_PUBLIC_DOMAIN", "").strip()
    if railway_domain:
        expected.add(normalized(railway_domain if "://" in railway_domain else f"https://{railway_domain}"))
    # Additional custom domains must be explicitly allowlisted, never inferred
    # from an untrusted forwarded-host header.
    for allowed in os.getenv("DASHBOARD_ALLOWED_ORIGINS", "").split(","):
        if allowed.strip():
            expected.add(normalized(allowed.strip()))

    submitted_origin = normalized(submitted, allow_path=bool(referer and not origin))
    if submitted_origin and submitted_origin in expected:
        return True

    # Fetch Metadata is browser-controlled (scripts cannot set Sec-Fetch-Site).
    # It safely covers reverse-proxy host rewriting and privacy modes that omit
    # or serialize Origin, while rejecting cross-site and same-site subdomains.
    return request.headers.get("Sec-Fetch-Site", "").strip().lower() == "same-origin"


def _friendly_account_reconciliation_issue(halt_reason: str, fallback: str) -> str:
    """Translate safe reconciliation reasons into clear, nontechnical guidance."""
    prefix = "Exchange reconciliation failed: "
    if not isinstance(halt_reason, str) or not halt_reason.startswith(prefix):
        return fallback
    detail = halt_reason[len(prefix):]
    mismatch_prefix = "balance mismatch for configured asset "
    if detail.startswith(mismatch_prefix):
        mismatch = detail[len(mismatch_prefix):].strip()
        asset, _, values = mismatch.partition(":")
        asset = asset.strip()
        if 1 <= len(asset) <= 16 and asset.isalnum():
            if values:
                values = values.split(";", 1)[0].strip()
                return (
                    f"Binance reports {asset} balance {values}. The saved balance and tracked positions do not match; "
                    "new entries are paused. Check the exchange fills before resuming."
                )
            return (
                f"Binance reports a different {asset} balance from the bot's records. "
                "New entries are paused until the account is reviewed."
            )
    if detail == "unresolved local order intent exists":
        return (
            "The bot has an order whose final Binance status is unconfirmed. "
            "Check Binance order history before resuming."
        )
    if detail == "unreconciled open order exists on the account":
        return (
            "Binance has an order the bot cannot match to its records. "
            "Review open orders before resuming."
        )
    if detail.startswith("Demo reset review requires"):
        return f"{detail}. Trading remains paused."
    return fallback


@web.middleware
async def dashboard_auth(request, handler):
    """Protect dashboard data and enforce read-only viewer access."""
    nonce = secrets.token_urlsafe(18)
    request["csp_nonce"] = nonce
    try:
        response = await _dashboard_auth_request(request, handler, nonce)
    except web.HTTPException as exc:
        response = exc
    except Exception as exc:
        error_id = secrets.token_hex(4)
        logger.exception("Dashboard request failed [%s]", error_id)
        response = web.Response(
            text=f"Dashboard request failed ({type(exc).__name__}; reference {error_id}).",
            status=500,
        )
    _apply_security_headers(response, request, nonce)
    return response


async def _dashboard_auth_request(request, handler, nonce: str):
    credentials = _configured_access_credentials()
    dashboard_access_configured = any(
        role in {"operator", "viewer"} and configured
        for role, configured, _actor in credentials
    )
    path = request.path
    # These are the only unauthenticated routes: login, static login assets,
    # and Railway's minimal process-liveness probe. Glossary and readiness are private.
    if (path.startswith("/assets/") or path == "/api/login"
            or path == "/logout" or path == "/health/liveness"):
        if path == "/api/login" and request.method != "POST":
            return web.Response(status=405, headers={"Allow": "POST"})
        return await handler(request)

    live_path = _is_live_access_path(path)
    if not dashboard_access_configured:
        return web.json_response({"error": "Dashboard access is disabled because its access token is not configured"}, status=503)

    role = _dashboard_role(request)
    if not role:
        if path.startswith("/api/") or _provided_dashboard_token(request):
            details = _dashboard_actor_details(request)
            details.update({"path": path[:160], "method": request.method, "response_status": 401 if path.startswith("/api/") else 200})
            _append_dashboard_audit(request, "dashboard_access_denied", details)
        if path.startswith("/api/"):
            return web.json_response({"error": "Unauthorized: a valid dashboard access token is required"}, status=401)
        error = "Invalid access token." if request.query.get("error") == "1" else ""
        html = LOGIN_HTML.replace("<!--LOGIN_ERROR-->", error)
        html = _nonce_html(html, nonce)
        return web.Response(text=html, content_type="text/html", status=200)

    request["dashboard_role"] = role
    if live_path and role == "viewer":
        response = web.json_response({"error": "Live access is available to the admin account only."}, status=403) if path.startswith("/api/") else web.Response(text="Live access is available to the admin account only.", status=403)
        details = _dashboard_actor_details(request, role)
        details.update({"path": path[:160], "method": request.method, "response_status": 403})
        _append_dashboard_audit(request, "dashboard_access_denied", details)
        return response
    if role == "viewer":
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            details = _dashboard_actor_details(request, role)
            details.update({"path": path[:160], "method": request.method, "response_status": 403})
            _append_dashboard_audit(request, "dashboard_access_denied", details)
            return web.json_response({"error": "Viewer access is read-only."}, status=403)
        allowed_viewer_paths = {"/", "/logs", "/strategy", "/terms", "/logout", "/api/status", "/api/logs", "/api/candles"}
        if path not in allowed_viewer_paths:
            details = _dashboard_actor_details(request, role)
            details.update({"path": path[:160], "method": request.method, "response_status": 403})
            _append_dashboard_audit(request, "dashboard_access_denied", details)
            return web.Response(text="This page contains private account or trade details and is available to the account owner only.", status=403, content_type="text/plain")

    if request.method not in {"GET", "HEAD", "OPTIONS"} and _request_session_id(request) and not _is_same_origin(request):
        details = _dashboard_actor_details(request, role)
        details.update({"path": path[:160], "method": request.method, "response_status": 403})
        _append_dashboard_audit(request, "dashboard_access_denied", details)
        return web.json_response({"error": "Same-origin request required"}, status=403)
    def audit_action(response_status: int) -> None:
        details = _dashboard_actor_details(request, role)
        details.update({"path": path[:160], "method": request.method, "response_status": response_status})
        action_details = request.get("dashboard_audit_action")
        if isinstance(action_details, dict):
            for key in ("action", "symbol", "side", "amount", "use_stop_loss"):
                value = action_details.get(key)
                if isinstance(value, (str, bool, int, float)):
                    details[key] = str(value)[:48] if not isinstance(value, bool) else value
        _append_dashboard_audit(request, "dashboard_action", details)

    try:
        response = await handler(request)
    except web.HTTPException as exc:
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            audit_action(exc.status)
        raise
    except Exception:
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            audit_action(500)
        raise
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        audit_action(getattr(response, "status", 200))
    elif request.method == "GET" and not path.startswith(("/api/", "/assets/")) and path != "/health/liveness":
        details = _dashboard_actor_details(request, role)
        details.update({"path": path[:160], "method": request.method, "response_status": getattr(response, "status", 200)})
        _append_dashboard_audit(request, "dashboard_page_view", details)
    return response


def dashboard_bind_host():
    """Use loopback locally and a platform-facing bind inside Railway."""
    configured = os.getenv("DASHBOARD_HOST", "").strip()
    if configured:
        return configured
    railway = any(os.getenv(name) for name in (
        "RAILWAY_ENVIRONMENT", "RAILWAY_PUBLIC_DOMAIN", "RAILWAY_PROJECT_ID",
    ))
    return "0.0.0.0" if railway else "127.0.0.1"


def _paper_navigation(filename, role):
    def link(path, title):
        page = path.strip("/").replace("-", "_") or "overview"
        if page == "experiments":
            page = "funding_rebound"
        if page == "terms":
            page = "glossary"
        attrs = 'class="nav-link active" aria-current="page"' if filename == page + ".html" else 'class="nav-link"'
        return f'<a {attrs} href="{path}">{title}</a>'

    destinations = [("/", "Overview")]
    live = ""
    if role == "operator":
        destinations += [("/futures-paper", "Futures Paper"), ("/positions", "Positions"),
                         ("/trade-desk", "Trade desk"), ("/history", "Trade history"),
                         ("/analytics", "Analytics")]
        live = '<a class="nav-link workspace-switch" href="/live" data-live-switch>Live workspace</a>'
    destinations.append(("/strategy", "Strategy"))
    if role == "operator":
        destinations.append(("/experiments", "Experiments"))
    destinations += [("/logs", "Decision logs"), ("/terms", "Glossary")]
    links = "".join(link(*item) for item in destinations)
    return f'''<nav class="paper-nav" aria-label="Dashboard"><div class="nav-inner">
      <a class="brand" href="/">Trading Lab</a><div class="nav-links">{links}</div>
      <div class="paper-utilities">{live}<a class="session-logout" href="/logout">Log out</a>
      <button class="theme-toggle" type="button" data-theme-toggle aria-label="Switch to dark mode"><span aria-hidden="true">◐</span><span data-theme-label>Dark mode</span></button>
      </div></div></nav>'''


def _trial_automatic_closes(trades, book):
    """Verified Trial Demo trades opened and closed automatically within the paper window."""
    start, end = (datetime.fromisoformat(book[key]) for key in ("start", "end"))
    routes = {"macro_donchian_ema72", "macro_trend_pullback", "downtrend_rsi_recovery_testnet"}
    automatic = []
    assisted = 0
    for trade in normalize_trade_records(trades):
        if trade.get("action") != "SELL" or trade.get("route") not in routes:
            continue
        opened = datetime.fromisoformat(trade["entry_time"])
        closed = datetime.fromisoformat(trade["timestamp"])
        if not start <= opened <= closed <= end:
            continue
        reason = str(trade.get("reason") or "").strip().lower()
        if not reason or "manual" in reason:
            assisted += 1
            continue
        automatic.append(trade)
    rows, incomplete = _closed_trade_rows(automatic)
    return {"closes": len(rows), "closed_net": sum(t["net_pnl"] for t in rows),
            "assisted": assisted, "unverified": incomplete}


def _closed_trade_rows(trades):
    """Project verified closes from normalized durable trade records."""
    complete = []
    incomplete_count = 0
    for trade in trades:
        if trade.get("action") != "SELL":
            continue
        try:
            pnl = float(trade.get("pnl"))
            fee = float(trade.get("fee"))
            valid = (trade.get("accounting_complete") is not False
                     and math.isfinite(pnl) and math.isfinite(fee) and fee >= 0)
        except (TypeError, ValueError, OverflowError):
            valid = False
        if not valid:
            incomplete_count += 1
            continue
        complete.append({
            "origin": origin(trade),
            "symbol": str(trade.get("symbol") or "Unknown")[:32],
            "strategy": str(trade.get("strategy") or "Unknown")[:64],
            "exit_time": trade.get("timestamp"),
            "net_pnl": pnl,
            "fee": fee,
        })
    return complete, incomplete_count


class WebDashboard:
    def __init__(self, port: int = None):
        self.port = port or int(os.getenv("PORT", 5000))
        self.host = dashboard_bind_host()
        self.config = BotConfig()
        self.bot = TradingBot(self.config)
        # Live manual trades use their own exchange connector and order ledger;
        # the automated Demo bot is deliberately never attached to this path.
        self.live_manual = LiveManualDesk(
            self.bot.risk_manager.store,
            self.config.strategy.trading_pairs,
        )
        self._status_cache = None
        self._status_cache_time = 0.0
        self._status_cache_ttl = 5.0
        try:
            self.initial_balance = float(os.getenv("INITIAL_BALANCE", "10000.0"))
        except ValueError:
            self.initial_balance = 0.0
        if not (self.initial_balance > 0 and self.initial_balance < float("inf")):
            raise ValueError("INITIAL_BALANCE must be a finite positive number")
        self.app = web.Application(middlewares=[dashboard_auth])
        self.app["bot"] = self.bot
        self.app["config"] = self.config
        self.bg_task = None
        self._worker_state = "starting"
        self._worker_interval_seconds = 60
        self._worker_cycle_started_at = None
        self._worker_cycle_completed_at = None
        self._worker_last_cycle_ok = None
        self._worker_last_error = ""
        self._setup_routes()
        self._setup_lifecycle()

    def _setup_routes(self):
        self.app.router.add_get('/', self.handle_index)
        self.app.router.add_get('/trial-paper', self.handle_funding_rebound)
        self.app.router.add_get('/live', self.handle_live_workspace)
        self.app.router.add_get('/live/{view:trade-desk|positions|orders|activity|account}', self.handle_live_workspace)
        self.app.router.add_get('/api/live/status', self.handle_live_status)
        self.app.router.add_get('/api/live/candles', self.handle_live_candles)
        self.app.router.add_get('/api/live/orders', self.handle_live_orders)
        self.app.router.add_post('/api/live/orders', self.handle_live_manual_order)
        self.app.router.add_get('/api/live/positions', self.handle_live_positions)
        self.app.router.add_get('/api/live/activity', self.handle_live_activity)
        self.app.router.add_get('/positions', self.handle_positions)
        self.app.router.add_get('/history', self.handle_history)
        self.app.router.add_get('/analytics', self.handle_analytics)
        self.app.router.add_get('/api/analytics', self.handle_analytics_api)
        self.app.router.add_get('/logs', self.handle_logs)
        self.app.router.add_get('/access-logs', self.handle_access_logs)
        self.app.router.add_get('/api/access-logs', self.handle_access_logs_api)
        self.app.router.add_get('/strategy', self.handle_strategy)
        self.app.router.add_get('/trade-desk', self.handle_trade_desk)
        self.app.router.add_get('/experiments', self.handle_experiments)
        self.app.router.add_get('/futures-paper', self.handle_futures_paper)
        self.app.router.add_get('/api/futures-paper', self.handle_futures_paper_api)
        self.app.router.add_get('/funding-rebound', self.handle_funding_rebound)
        self.app.router.add_get('/api/funding-rebound', self.handle_funding_rebound_api)
        self.app.router.add_get('/api/experiments/results', self.handle_strategy_research)
        self.app.router.add_get('/api/experiments/execution', self.handle_execution_review)
        self.app.router.add_get('/terms', self.handle_terms)
        self.app.router.add_get('/assets/{name}', self.handle_asset)
        self.app.router.add_get('/health/liveness', self.handle_liveness)
        self.app.router.add_get('/health/readiness', self.handle_readiness)
        self.app.router.add_post('/api/login', self.handle_login)
        self.app.router.add_get('/logout', self.handle_logout)
        self.app.router.add_get('/api/status', self.handle_status)
        self.app.router.add_get('/api/logs', self.handle_logs_api)
        self.app.router.add_get('/api/candles', self.handle_candles)
        self.app.router.add_post('/api/run-cycle', self.handle_run_cycle)
        self.app.router.add_post('/api/reconcile-orders-only', self.handle_reconcile_orders_only)
        self.app.router.add_post('/api/exit-only', self.handle_exit_only)
        self.app.router.add_post('/api/review-demo-reset', self.handle_demo_reset_review)
        self.app.router.add_post('/api/review-demo-balance', self.handle_demo_balance_review)
        self.app.router.add_post('/api/resume', self.handle_resume_entries)
        self.app.router.add_post('/api/clear-route-halts', self.handle_clear_route_halts)
        self.app.router.add_post('/api/emergency-stop', self.handle_emergency_stop)
        self.app.router.add_post('/api/close-position', self.handle_close_position)
        self.app.router.add_post('/api/manual-demo-buy', self.handle_manual_demo_buy)
        self.app.router.add_post('/api/reconcile-external-close', self.handle_reconcile_external_close)
        self.app.router.add_post('/api/reconcile-closed-trade', self.handle_reconcile_closed_trade)
        self.app.router.add_post('/api/testnet-smoke-trade', self.handle_testnet_smoke_trade)
        self.app.router.add_post('/api/test-notification', self.handle_test_notification)
        self.app.router.add_get('/api/account-diagnostic', self.handle_account_diagnostic)
        self.app.router.add_get('/api/trades/summary', self.handle_trades_summary)
        self.app.router.add_get('/api/trades/export.csv', self.handle_trades_export)

    async def handle_terms(self, request):
        """Serve the terms and glossary page."""
        return await self._serve_page("glossary.html", request)

    async def handle_positions(self, request):
        return await self._serve_page("positions.html", request)

    async def handle_history(self, request):
        return await self._serve_page("history.html", request)

    async def handle_analytics(self, request):
        return await self._serve_page("analytics.html", request)

    async def handle_logs(self, request):
        return await self._serve_page("logs.html", request)

    async def handle_access_logs(self, request):
        return await self._serve_page("access_logs.html", request)

    async def handle_strategy(self, request):
        return await self._serve_page("strategy.html", request)

    async def handle_experiments(self, request):
        return await self.handle_funding_rebound(request)

    async def handle_strategy_research(self, request):
        """Aggregate simulation reports from the isolated private reader."""
        headers = {"Cache-Control": "private, no-store"}
        try:
            from aiohttp import ClientSession, ClientTimeout
            async with ClientSession(timeout=ClientTimeout(total=5)) as client:
                async with client.get("http://experiment-reports.railway.internal:8796/scores/accounts",
                                      allow_redirects=False) as response:
                    if response.status != 200 or not 0 < (response.content_length or 0) <= 524288:
                        raise ValueError("Unavailable")
                    result = await response.json()
                    if (not isinstance(result, dict) or set(result) != {"days", "weekly", "accounts"}
                            or not all(isinstance(group, list) for group in result.values())):
                        raise ValueError("Invalid report")
        except (ClientError, asyncio.TimeoutError, ValueError, TypeError, OverflowError):
            return web.json_response({"error": "Research unavailable"}, status=503, headers=headers)
        return web.json_response(result, headers=headers)

    async def handle_execution_review(self, request):
        from futures_paper_view import read_execution_review
        headers = {"Cache-Control": "no-store"}
        try:
            data = await read_execution_review()
        except (ClientError, asyncio.TimeoutError, ValueError, KeyError, TypeError, OverflowError):
            return web.json_response({"error": "Review unavailable"}, status=503, headers=headers)
        return web.json_response(data, headers=headers)

    async def handle_futures_paper(self, request):
        return await self._serve_page("futures_paper.html", request)

    async def handle_futures_paper_api(self, request):
        return await self._paper_comparison_response(comparison)

    async def handle_funding_rebound(self, request):
        return await self._serve_page("funding_rebound.html", request)

    async def handle_funding_rebound_api(self, request):
        return await self._paper_comparison_response(funding_rebound)

    async def _paper_comparison_response(self, view):
        headers = {"Cache-Control": "no-store"}
        try:
            data = await read_comparison(view)
        except (ClientError, TimeoutError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
            return web.json_response({"error": "Paper comparison unavailable"}, status=503, headers=headers)
        tape = data.pop("_execution", None)
        if view is funding_rebound and data.get("main"):
            data["trial_demo"] = None
            data["restricted"] = None
            try:
                exchange = self.config.exchange
                if exchange.paper_trading and exchange.paper_environment == "demo":
                    trades = await asyncio.to_thread(self.bot.risk_manager.store.list_trades, 20000)
                    data["trial_demo"] = _trial_automatic_closes(trades, data["main"])
                    if tape:
                        from demo_replay import compare
                        data["restricted"] = await asyncio.to_thread(
                            compare, tape, self.bot.risk_manager.store, self.config, data["main"],
                            include_lab=True)
            except Exception:
                logger.exception("Trial Demo comparison unavailable")
        return web.json_response(data, headers=headers)

    async def handle_trade_desk(self, request):
        return await self._serve_page("trade_desk.html", request)

    async def handle_live_workspace(self, request):
        """Serve a distinct live-manual workspace; no live executor is attached."""
        html_path = Path(__file__).parent / "templates" / "live_workspace.html"
        try:
            page = html_path.read_text(encoding="utf-8")
        except OSError:
            logger.exception("Live workspace page could not be read")
            raise web.HTTPServiceUnavailable(text="Live workspace page could not be loaded.")
        view = request.match_info.get("view", "overview")
        if view not in {"overview", "trade-desk", "positions", "orders", "activity", "account"}:
            raise web.HTTPNotFound()
        page = page.replace("<body>", f'<body data-dashboard-role="operator" data-live-view="{view}">', 1)
        page = _nonce_html(page, request["csp_nonce"])
        response = web.Response(text=page, content_type="text/html")
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        return response

    async def handle_live_status(self, request):
        """Return independent manual-Live account state without touching the bot account."""
        loop = asyncio.get_running_loop()
        try:
            state = await loop.run_in_executor(None, self.live_manual.snapshot)
        except Exception as exc:
            state = {"connected": False, "ready": False,
                     "message": f"Live account check failed ({type(exc).__name__}). No order is available."}
        payload = dict(state)
        payload.update({
            "live_account_connected": bool(state.get("connected")),
            "live_order_submission_enabled": bool(state.get("buy_ready") or state.get("sell_ready") or state.get("ready")),
            "live_execution_configured": bool(state.get("buy_ready") or state.get("sell_ready") or state.get("ready")),
            "buy_ready": bool(state.get("buy_ready", state.get("ready"))),
            "sell_ready": bool(state.get("sell_ready", state.get("ready"))),
            "account_check_available": True,
            "market_data_source": "public Binance Spot market data",
            "manual_only": True,
        })
        return web.json_response(payload, headers={"Cache-Control": "no-store"})

    async def handle_live_candles(self, request):
        """Serve only unauthenticated public candles to the live workspace."""
        symbol = request.query.get("symbol", "").strip()
        timeframe = request.query.get("timeframe", "1h")
        allowed_symbols = {
            pair.strip() for pair in getattr(self.config.strategy, "trading_pairs", [])
            if isinstance(pair, str)
        }
        if symbol not in allowed_symbols:
            return web.json_response({"error": "Choose a configured market."}, status=400)
        if timeframe not in {"15m", "1h", "4h", "1d"}:
            return web.json_response({"error": "Unsupported chart timeframe."}, status=400)
        timeframe_ms = {"15m": 900_000, "1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000}[timeframe]
        try:
            public_exchange = self.live_manual.public_client()
        except Exception:
            public_exchange = None
        if public_exchange is None:
            return web.json_response(
                {"error": "Unauthenticated public market data is not configured. No private account request was made."},
                status=503, headers={"Cache-Control": "no-store"},
            )
        loop = asyncio.get_event_loop()
        try:
            candles = await loop.run_in_executor(
                None, public_exchange.fetch_ohlcv, symbol, timeframe, None, 100
            )
            ticker = await loop.run_in_executor(None, public_exchange.fetch_ticker, symbol)
        except Exception as exc:
            error_id = secrets.token_hex(4)
            logger.exception("Live workspace public market request failed for %s [%s]", symbol, error_id)
            return web.json_response(
                {"error": f"Public market data request failed ({type(exc).__name__}; reference {error_id}).", "error_id": error_id},
                status=502, headers={"Cache-Control": "no-store"},
            )
        try:
            price = float((ticker or {}).get("last"))
            timestamp = (ticker or {}).get("timestamp")
            if timestamp is None and (ticker or {}).get("datetime"):
                timestamp = public_exchange.parse8601(ticker["datetime"])
            age_ms = int(time.time() * 1000) - int(timestamp) if timestamp is not None else None
            if not math.isfinite(price) or price <= 0 or age_ms is None or age_ms < -5000 or age_ms > 120_000:
                raise ValueError("public ticker is missing, invalid, or stale")
            rows = []
            for candle in candles or []:
                if not isinstance(candle, (list, tuple)) or len(candle) < 6:
                    raise ValueError("public candle has an invalid shape")
                values = [float(value) for value in candle[:6]]
                if (
                    not all(math.isfinite(value) for value in values)
                    or values[0] <= 0
                    or values[0] != int(values[0])
                    or int(values[0]) % timeframe_ms != 0
                    or min(values[1:5]) <= 0
                    or values[5] < 0
                    or values[2] < max(values[1], values[4])
                    or values[3] > min(values[1], values[4])
                    or values[2] < values[3]
                ):
                    raise ValueError("public candle is invalid")
                if rows and int(values[0]) - rows[-1]["time"] != timeframe_ms:
                    raise ValueError("public candle sequence has a gap or duplicate")
                rows.append({
                    "time": int(values[0]), "open": values[1], "high": values[2],
                    "low": values[3], "close": values[4], "volume": values[5],
                })
            if not rows:
                raise ValueError("public candle response is empty")
            if rows[-1]["time"] > int(time.time() * 1000) + 2_000:
                raise ValueError("latest public candle is from the future")
        except (TypeError, ValueError, OverflowError) as exc:
            return web.json_response(
                {"error": f"Public market data failed validation ({str(exc)})."},
                status=502, headers={"Cache-Control": "no-store"},
            )
        return web.json_response({
            "symbol": symbol,
            "timeframe": timeframe,
            "price": price,
            "price_source": "Unauthenticated Binance Spot market data",
            "candles": rows,
        }, headers={"Cache-Control": "no-store"})

    async def handle_live_orders(self, request):
        loop = asyncio.get_running_loop()
        try:
            orders = await loop.run_in_executor(None, self.live_manual.orders, 100)
            return web.json_response({"orders": orders}, headers={"Cache-Control": "no-store"})
        except Exception as exc:
            logger.exception("Live manual order ledger read failed (%s)", type(exc).__name__)
            return web.json_response({"error": "Live order history could not be loaded."}, status=503,
                                     headers={"Cache-Control": "no-store"})

    async def handle_live_positions(self, request):
        loop = asyncio.get_running_loop()
        state = await loop.run_in_executor(None, self.live_manual.snapshot)
        if not state.get("connected"):
            return web.json_response({"error": state.get("message", "Live account is unavailable."), "positions": []},
                                     status=503, headers={"Cache-Control": "no-store"})
        positions = [{"symbol": symbol, **details} for symbol, details in (state.get("positions") or {}).items()]
        return web.json_response({"positions": positions}, headers={"Cache-Control": "no-store"})

    async def handle_live_activity(self, request):
        loop = asyncio.get_running_loop()
        try:
            events = await loop.run_in_executor(None, self.bot.risk_manager.store.list_live_manual_events, 100)
            return web.json_response({"events": events}, headers={"Cache-Control": "no-store"})
        except Exception as exc:
            logger.exception("Live manual activity read failed (%s)", type(exc).__name__)
            return web.json_response({"error": "Live activity could not be loaded."}, status=503,
                                     headers={"Cache-Control": "no-store"})

    async def handle_live_manual_order(self, request):
        """Submit one operator-confirmed manual Live Spot buy or sell."""
        if not self._is_valid_origin(request):
            return web.json_response(
                {"success": False, "message": "Same-origin request required. No order was sent."}, status=403
            )
        try:
            payload = await request.json()
        except Exception:
            payload = None
        if not isinstance(payload, dict):
            return web.json_response({"success": False, "message": "Order request is not valid JSON. No order was sent."}, status=400)
        if payload.get("confirmed") is not True:
            return web.json_response({"success": False, "message": "Confirm the Live order before sending it."}, status=400)
        side = payload.get("side")
        symbol = payload.get("symbol")
        request_id = payload.get("request_id")
        amount = payload.get("amount")
        use_stop_loss = payload.get("use_stop_loss", False)
        if not isinstance(side, str) or side.lower() not in {"buy", "sell"}:
            return web.json_response({"success": False, "message": "Choose Buy or Sell. No order was sent."}, status=400)
        if not isinstance(symbol, str) or not isinstance(request_id, str):
            return web.json_response({"success": False, "message": "Choose a market and refresh the order form. No order was sent."}, status=400)
        if not isinstance(use_stop_loss, bool):
            return web.json_response({"success": False, "message": "Choose whether to use a protective stop. No order was sent."}, status=400)
        request["dashboard_audit_action"] = {
            "action": "live_manual_order",
            "symbol": symbol,
            "side": side.lower(),
            "amount": amount if isinstance(amount, (str, int, float)) else "invalid",
            "use_stop_loss": use_stop_loss,
        }
        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(
            None,
            lambda: self.live_manual.place_order(
                side=side.lower(), symbol=symbol, request_id=request_id,
                amount=amount, use_stop_loss=use_stop_loss,
            ),
        )
        status = 200 if result.get("success") else 409
        return web.json_response(result, status=status, headers={"Cache-Control": "no-store"})

    async def _serve_page(self, filename, request):
        html_path = Path(__file__).parent / "templates" / filename
        try:
            page = html_path.read_text(encoding="utf-8")
        except OSError:
            logger.exception("Dashboard page could not be read: %s", filename)
            raise web.HTTPServiceUnavailable(text="Dashboard page is temporarily unavailable.")
        # The middleware records the authenticated role on the request.
        # Render it into the page so presentation can hide controls as well;
        # server-side route checks remain the actual security boundary.
        role = request.get("dashboard_role", "operator")
        # Apply the saved theme before first paint on authenticated paper pages.
        page = page.replace("<head>", """<head>
<script>try { if (localStorage.getItem('trading-lab-theme') === 'dark') document.documentElement.dataset.theme = 'dark'; } catch {}</script>
<style media="(prefers-reduced-motion: no-preference)">@view-transition { navigation: auto; }</style>""", 1)
        page = page.replace("<body>", f'<body data-dashboard-role="{role}">', 1)
        page = page.replace("<!--PAPER_NAV-->", _paper_navigation(filename, role), 1)
        if role == "operator":
            page = page.replace(
                "<!--ACCESS_LOG_FILTER-->",
                '<button class="log-filter" type="button" data-filter="access" aria-pressed="false">Access logs</button>',
                1,
            )
        else:
            page = page.replace("<!--ACCESS_LOG_FILTER-->", "", 1)
        if role == "viewer":
            page = page.replace("</nav>", '</nav><div class="viewer-access-banner">Viewer access</div>', 1)
        page = _nonce_html(page, request["csp_nonce"])
        resp = web.Response(text=page, content_type="text/html")
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate, max-age=0"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
        return resp

    async def handle_asset(self, request):
        # Only serve explicitly supported shared assets; never accept arbitrary paths.
        assets = {"app.css": ("app.css", "text/css"), "app.js": ("app.js", "application/javascript")}
        asset_path = assets.get(request.match_info.get("name"))
        if asset_path is None:
            raise web.HTTPNotFound()
        asset_name, content_type = asset_path
        asset_file = Path(__file__).parent / "templates" / asset_name
        try:
            content = asset_file.read_bytes()
        except OSError:
            logger.exception("Dashboard asset could not be read: %s", asset_name)
            raise web.HTTPServiceUnavailable(text="Dashboard assets are temporarily unavailable.")
        resp = web.Response(body=content, content_type=content_type)
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate, max-age=0"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
        return resp

    async def handle_liveness(self, request):
        """Unauthenticated liveness probe (F-16). Reports if web event loop is alive."""
        return web.json_response({
            "status": "alive",
            "service": "trading-bot",
            "timestamp": int(time.time() * 1000)
        })

    async def handle_readiness(self, request):
        """Readiness probe reporting operational bot status without exposing secrets (F-16)."""
        risk = self.bot.risk_manager
        exchange = self.bot.exchange
        is_reconciled = self.bot._last_reconciliation_ok
        is_halted = risk._is_halted
        is_fallback_sim = getattr(exchange, "is_fallback_simulated", False)
        mode = risk.entry_mode()
        now = time.time()
        completed_at = self._worker_cycle_completed_at
        cycle_age = max(0, int(now - completed_at)) if completed_at is not None else None
        max_cycle_age = max(300, self._worker_interval_seconds * 5)
        worker_stale = cycle_age is None or cycle_age > max_cycle_age
        worker_task_alive = self.bg_task is not None and not self.bg_task.done()
        worker_ready = (
            worker_task_alive and self._worker_state == "running"
            and self._worker_last_cycle_ok is True and not worker_stale
        )
        ready = (is_reconciled or is_fallback_sim) and not is_halted and worker_ready
        status_code = 200 if ready else 503
        return web.json_response({
            "status": "ready" if ready else "not_ready",
            "halted": is_halted,
            "entry_mode": mode,
            "reconciled": is_reconciled,
            "fallback_simulated": is_fallback_sim,
            "worker": {
                "state": "stale" if worker_stale and worker_task_alive else self._worker_state,
                "task_alive": worker_task_alive,
                "cycle_in_progress": self._worker_cycle_started_at is not None
                    and (completed_at is None or self._worker_cycle_started_at > completed_at),
                "last_cycle_ok": self._worker_last_cycle_ok,
                "last_cycle_completed_at": datetime.fromtimestamp(
                    completed_at, timezone.utc
                ).isoformat() if completed_at is not None else None,
                "last_cycle_age_seconds": cycle_age,
                "stale_after_seconds": max_cycle_age,
                "last_error": self._worker_last_error or None,
            },
            "timestamp": int(now * 1000)
        }, status=status_code)

    def _setup_lifecycle(self):
        self.app.on_startup.append(self.start_background_tasks)
        self.app.on_cleanup.append(self.cleanup_background_tasks)

    async def start_background_tasks(self, app):
        """Start 24/7 continuous trading loop in the background."""
        try:
            self.bot.risk_manager.store.append_event("worker_started", {})
        except Exception as exc:
            logger.warning("Could not record worker start event: %s", type(exc).__name__)
        if (self.config.exchange.paper_trading
                and self.config.exchange.paper_environment == "demo"
                and not getattr(self.bot.exchange, "is_fallback_simulated", False)):
            try:
                pending_reviews = self.bot._pending_external_close_accounting()
            except Exception as exc:
                pending_reviews = []
                logger.warning("Could not inspect pending Demo trade accounting (%s)", type(exc).__name__)
            if len(pending_reviews) == 1:
                loop = asyncio.get_running_loop()
                result = await loop.run_in_executor(None, self.bot.reconcile_closed_external_trade)
                if result.get("success"):
                    logger.info("Completed verified historical Demo trade accounting review")
                else:
                    logger.warning("Historical Demo trade review remains pending: %s", result.get("message", "verification incomplete"))
        self.bg_task = asyncio.create_task(self.background_trading_loop(app))
        self._worker_state = "starting"
        logger.info("🚀 24/7 background trading worker activated.")

    async def cleanup_background_tasks(self, app):
        """Gracefully stop background loop on shutdown."""
        if self.bg_task:
            self.bg_task.cancel()
            try:
                await self.bg_task
            except asyncio.CancelledError:
                pass
        self._worker_state = "stopped"
        logger.info("Background trading worker stopped.")

    async def background_trading_loop(self, app):
        """Continuous market monitoring and trade execution loop."""
        try:
            interval = int(os.getenv("INTERVAL_SECONDS", "60"))
        except ValueError:
            interval = 60
        interval = min(max(interval, 1), 3600)
        self._worker_interval_seconds = interval
        logger.info("Background trading loop active (interval: %ss)", interval)

        while True:
            try:
                config_errors = self.config.validate()
                if config_errors:
                    self._worker_state = "degraded"
                    self._worker_last_cycle_ok = False
                    self._worker_last_error = "configuration_invalid"
                    logger.error("Trading cycle skipped because configuration is invalid: %s", "; ".join(config_errors))
                    await asyncio.sleep(interval)
                    continue

                loop = asyncio.get_event_loop()
                self._worker_state = "running"
                self._worker_cycle_started_at = time.time()
                cycle_ok = await loop.run_in_executor(None, self.bot.run_cycle)
                self._worker_cycle_completed_at = time.time()
                self._worker_last_cycle_ok = bool(cycle_ok)
                self._worker_state = "running" if cycle_ok else "degraded"
                self._worker_last_error = "" if cycle_ok else "cycle_not_completed_successfully"

            except asyncio.CancelledError:
                self._worker_state = "stopped"
                break
            except Exception as e:
                # Exchange/network exceptions may contain signed URLs or API
                # metadata. Log the class only; endpoint handlers expose safe
                # actionable messages where appropriate. Include only the final
                # source location so worker faults can be diagnosed without
                # logging exception text or request/account data.
                self._worker_state = "degraded"
                self._worker_last_cycle_ok = False
                self._worker_last_error = type(e).__name__
                tb = e.__traceback__
                while tb is not None and tb.tb_next is not None:
                    tb = tb.tb_next
                source = (
                    f"{Path(tb.tb_frame.f_code.co_filename).name}:{tb.tb_lineno}"
                    if tb is not None else "unknown"
                )
                logger.error(
                    "Error in continuous background loop (%s at %s)",
                    type(e).__name__, source,
                )

            await asyncio.sleep(interval)

    @staticmethod
    def _is_valid_origin(request) -> bool:
        return _is_same_origin(request)

    @staticmethod
    def _secure_cookie(request) -> bool:
        return _request_is_secure(request)

    async def handle_login(self, request):
        if not any(token for _role, token, _actor in _configured_access_credentials() if token):
            raise web.HTTPServiceUnavailable(text="Dashboard access is disabled because its access token is not configured")
        now = time.monotonic()
        ip = request.remote or "unknown"
        for stale_ip, stamps in list(_LOGIN_FAILURES.items()):
            recent = [stamp for stamp in stamps if now - stamp < _LOGIN_WINDOW_SECONDS]
            if recent:
                _LOGIN_FAILURES[stale_ip] = recent
            else:
                _LOGIN_FAILURES.pop(stale_ip, None)
        if len(_LOGIN_FAILURES) >= 10_000 and ip not in _LOGIN_FAILURES:
            _append_dashboard_audit(request, "dashboard_login_throttled", _dashboard_actor_details(request))
            return web.Response(text="Too many login attempts; try again later", status=429)
        failures = [stamp for stamp in _LOGIN_FAILURES.get(ip, []) if now - stamp < _LOGIN_WINDOW_SECONDS]
        _LOGIN_FAILURES[ip] = failures
        if len(failures) >= _LOGIN_MAX_FAILURES:
            _append_dashboard_audit(request, "dashboard_login_throttled", _dashboard_actor_details(request))
            raise web.HTTPTooManyRequests(text="Too many login attempts; try again later")
        if (request.headers.get("Origin") or request.headers.get("Referer")) and not _is_same_origin(request):
            details = _dashboard_actor_details(request)
            details["reason"] = "origin_rejected"
            _append_dashboard_audit(request, "dashboard_login_failed", details)
            return web.Response(text="Sign-in request origin was not accepted.", status=403)
        data = await request.post()
        submitted = data.get("token", "").strip()
        role = _role_for_access_token(submitted)
        if role:
            _LOGIN_FAILURES.pop(ip, None)
            resp = web.HTTPFound("/")
            try:
                actor_id = _actor_for_access_token(submitted) or role
                session_id = _issue_dashboard_session(role, actor_id)
            except ValueError:
                raise web.HTTPServiceUnavailable(text="Dashboard sign-in is temporarily unavailable")
            audit = _dashboard_actor_details(request, role)
            audit.update({"actor_id": actor_id, "session_ref": _session_digest(session_id)[:16], "path": "/api/login", "method": "POST"})
            _append_dashboard_audit(request, "dashboard_login_success", audit)
            secure = self._secure_cookie(request)
            resp.set_cookie(_session_cookie_name(request), session_id, path="/", httponly=True, secure=secure, samesite="Strict")
            resp.del_cookie("dashboard_token", path="/")
            return resp
        failures.append(now)
        _LOGIN_FAILURES[ip] = failures
        details = _dashboard_actor_details(request)
        details["reason"] = "invalid_or_ambiguous_token"
        _append_dashboard_audit(request, "dashboard_login_failed", details)
        return web.HTTPFound("/?error=1")

    async def handle_logout(self, request):
        resp = web.HTTPFound("/")
        session_id = _request_session_id(request)
        role = _dashboard_session_role(session_id)
        details = _dashboard_actor_details(request, role)
        details.update({"path": "/logout", "method": "GET"})
        _append_dashboard_audit(request, "dashboard_logout", details)
        _revoke_dashboard_session(session_id)
        resp.del_cookie(_SESSION_COOKIE, path="/")
        resp.del_cookie(_SECURE_SESSION_COOKIE, path="/", secure=True)
        resp.del_cookie("dashboard_token", path="/")
        return resp

    async def handle_index(self, request):
        """Serve the HTML dashboard."""
        return await self._serve_page("overview.html", request)

    async def _get_current_status(self) -> dict:
        """Fetch real-time bot and market status tailored for beginners."""
        loop = asyncio.get_event_loop()
        exchange = self.bot.exchange
        risk = self.bot.risk_manager

        # 1. Fetch cash independently from open-order permission. This lets
        # the dashboard show a valid balance while still blocking trading if
        # full account reconciliation is unavailable.
        account_issue = ""
        account = None
        try:
            account = await loop.run_in_executor(None, exchange.fetch_balance_snapshot)
            usdt_balance = float((account.get("free") or {}).get("USDT") or 0.0)
            account_available = True
        except Exception as exc:
            account_issue = str(exc) if isinstance(exc, AccountAccessError) else "Balance unavailable: the private account request failed."
            usdt_balance = None
            account_available = False
        is_fallback_sim = getattr(exchange, "is_fallback_simulated", False)
        if is_fallback_sim:
            account_available = True
            if not self.bot._last_reconciliation_ok:
                account_issue = (
                    f"{self.config.exchange.paper_environment.title()} keys were rejected by Binance. "
                    "The bot is using a simulated wallet with public Binance prices."
                )
        elif not self.bot._last_reconciliation_ok:
            account_issue = _friendly_account_reconciliation_issue(
                risk._halt_reason,
                self.bot._last_account_error or "Account reconciliation failed. Check exchange permissions and service logs.",
            )

        # 2. Fetch live prices
        prices = {}
        price_failures = []
        for sym in self.config.strategy.trading_pairs:
            sym = sym.strip()
            p = await loop.run_in_executor(None, exchange.get_current_price, sym)
            if p is not None and p > 0:
                prices[sym] = float(p)
            else:
                prices[sym] = None
                price_failures.append(sym)

        # 3. Read open positions & calculate live unrealized profit/loss
        positions = {}
        unrealized_total = 0.0
        has_unrealized_error = False
        for sym, pos in risk.open_positions.items():
            cur_p = prices.get(sym)
            if cur_p is None:
                has_unrealized_error = True
                pos_dict = pos.to_dict()
                pos_dict["current_price"] = None
                pos_dict["unrealized_pnl"] = None
                pos_dict["unrealized_pnl_pct"] = None
                pos_dict["estimated_net_pnl"] = None
                pos_dict["estimated_net_pnl_pct"] = None
                pos_dict["indicative_net_pnl"] = None
                pos_dict["indicative_net_pnl_pct"] = None
                pos_dict["pnl_review_required"] = not bool(getattr(pos, "accounting_complete", True))
                pos_dict["estimated_exit_fee"] = None
                pos_dict["estimated_exit_fee_rate"] = 0.001
                pos_dict["max_loss_dollars"] = round(abs(pos.entry_price - pos.stop_loss_price) * pos.amount, 2)
                pos_dict["stop_protected"] = bool(pos.stop_order_id)
                pos_dict["target_gain_dollars"] = (
                    round((pos.take_profit_price - pos.entry_price) * pos.amount, 2)
                    if pos.take_profit_price is not None else None
                )
                positions[sym] = pos_dict
            else:
                pos_pnl = (cur_p - pos.entry_price) * pos.amount
                pos_pnl_pct = ((cur_p - pos.entry_price) / pos.entry_price) * 100 if pos.entry_price > 0 else 0
                entry_fee_quote = max(0.0, float(getattr(pos, "entry_fee_quote", 0.0) or 0.0))
                estimated_exit_fee = cur_p * pos.amount * ESTIMATED_TAKER_FEE_RATE
                accounting_complete = bool(getattr(pos, "accounting_complete", True))
                # Preserve strict accounting status for realized/reconciled
                # figures, while still showing an explicitly provisional live
                # estimate for an open position whose fees need review.
                indicative_net_pnl = pos_pnl - entry_fee_quote - estimated_exit_fee
                indicative_net_pnl_pct = (
                    indicative_net_pnl / (pos.entry_price * pos.amount) * 100
                    if pos.entry_price > 0 and pos.amount > 0 else None
                )
                estimated_net_pnl = (
                    indicative_net_pnl
                    if accounting_complete else None
                )
                estimated_net_pnl_pct = (
                    estimated_net_pnl / (pos.entry_price * pos.amount) * 100
                    if estimated_net_pnl is not None and pos.entry_price > 0 and pos.amount > 0 else None
                )
                unrealized_total += pos_pnl

                pos_dict = pos.to_dict()
                pos_dict["current_price"] = cur_p
                pos_dict["unrealized_pnl"] = round(pos_pnl, 2)
                pos_dict["unrealized_pnl_pct"] = round(pos_pnl_pct, 2)
                pos_dict["estimated_net_pnl"] = round(estimated_net_pnl, 2) if estimated_net_pnl is not None else None
                pos_dict["estimated_net_pnl_pct"] = round(estimated_net_pnl_pct, 2) if estimated_net_pnl_pct is not None else None
                pos_dict["indicative_net_pnl"] = round(indicative_net_pnl, 2)
                pos_dict["indicative_net_pnl_pct"] = round(indicative_net_pnl_pct, 2) if indicative_net_pnl_pct is not None else None
                pos_dict["pnl_review_required"] = not accounting_complete
                pos_dict["estimated_exit_fee"] = round(estimated_exit_fee, 4)
                pos_dict["estimated_exit_fee_rate"] = ESTIMATED_TAKER_FEE_RATE
                pos_dict["max_loss_dollars"] = round(abs(pos.entry_price - pos.stop_loss_price) * pos.amount, 2)
                pos_dict["stop_protected"] = bool(pos.stop_order_id)
                pos_dict["target_gain_dollars"] = (
                    round((pos.take_profit_price - pos.entry_price) * pos.amount, 2)
                    if pos.take_profit_price is not None else None
                )
                positions[sym] = pos_dict

            if getattr(pos, "stop_policy", "exchange") == "operator_no_stop":
                # The price stored internally for sizing is only a reference;
                # it is not an active or guaranteed exit level.
                pos_dict["stop_loss_price"] = None
                pos_dict["max_loss_dollars"] = None
                pos_dict["stop_protected"] = False

        unresolved_orders = risk.store.unresolved_orders()
        partial_entry_review_symbol = (self.bot.protected_demo_partial_entry_review_symbol()
                                       if risk._is_halted and risk._halt_reason.startswith("Partial entry fill for ")
                                       else None)
        fee_review_symbols = (self.bot.protected_demo_fee_review_symbols()
                              if risk._is_halted and RiskManager.is_protected_accounting_review_halt(risk._halt_reason)
                              else ())
        pending_sell_intents = [intent for intent in unresolved_orders
                                if intent.get("state") in {"FILLED", "PARTIAL_CLOSED", "CANCELED", "REJECTED", "EXPIRED"}
                                and intent.get("exchange_order_id")
                                and str(intent.get("side", "")).lower() == "sell"]

        # 4. Total portfolio net worth = Cash + Open Position Values
        # If the exchange balance call failed or mark is missing, report unavailable (F-07, F-08).
        if not account_available or usdt_balance is None or has_unrealized_error:
            total_net_worth = None
        else:
            total_net_worth = usdt_balance + sum(
                p["amount"] * p["current_price"] for p in positions.values() if p.get("current_price") is not None
            )

        # Non-configured holdings on account (F-08)
        configured_bases = {p.split("/")[0].strip() for p in self.config.strategy.trading_pairs}
        unconfigured_holdings = {}
        if isinstance(account, dict):
            for asset, amt in (account.get("total") or {}).items():
                if asset != "USDT" and asset not in configured_bases:
                    try:
                        f_amt = float(amt)
                        if f_amt > 0:
                            unconfigured_holdings[asset] = f_amt
                    except (TypeError, ValueError):
                        pass

        # 5. Read completed trade history from the active durable store.
        trades = []
        list_trades = getattr(risk.store, "list_trades", None)
        if callable(list_trades):
            trades = list_trades(5000)
        elif self.bot.trade_log_path.exists():
            with open(self.bot.trade_log_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        trades.append(json.loads(line))
        raw_trade_count = len(trades)
        trades = normalize_trade_records(trades)

        # 6. Calculate reconciled performance statistics. Never turn an
        # unvalued-fee or partial-fill close into a zero-fee result.
        completed_sells, incomplete_count = _closed_trade_rows(trades)
        wide_closes = [row for row in completed_sells if row["origin"] == "Wide Swings"]
        closed_trade_review_candidates = []
        if (self.config.exchange.paper_trading
                and self.config.exchange.paper_environment == "demo"
                and not is_fallback_sim):
            try:
                closed_trade_review_candidates = self.bot._pending_external_close_accounting()
            except Exception:
                closed_trade_review_candidates = []
        realized_pnl = sum(t["net_pnl"] for t in completed_sells)
        total_fees = sum(t["fee"] for t in completed_sells)
        total_gain_loss = (
            None if total_net_worth is None or incomplete_count
            else realized_pnl + unrealized_total
        )
        gain_loss_pct = (
            ((total_gain_loss / self.initial_balance) * 100)
            if (total_gain_loss is not None and self.initial_balance > 0)
            else 0.0
        )

        winners = [t for t in completed_sells if t["net_pnl"] > 0]
        losers = [t for t in completed_sells if t["net_pnl"] <= 0]
        accuracy_pct = (len(winners) / len(completed_sells) * 100) if completed_sells else 0.0
        gross_profit = sum(t["net_pnl"] for t in winners)
        gross_loss = -sum(t["net_pnl"] for t in losers)
        profit_factor = gross_profit / gross_loss if gross_loss > 0 else None

        # Beginner explanation summary
        if len(positions) == 0:
            market_summary = "No positions are currently tracked. Strategy signals do not establish that an entry is safe or profitable."
        else:
            market_summary = f"The bot is tracking {len(positions)} open position(s). Stops are monitored by this process and are not guaranteed exchange-side protection."

        manual_max_quote = None
        if account_available and usdt_balance is not None and total_net_worth is not None:
            try:
                cash_cap = max(0.0, float(usdt_balance)) * 0.10
                position_cap = max(0.0, float(total_net_worth)) * float(self.config.risk.position_size_pct) / 100.0
                if math.isfinite(cash_cap) and math.isfinite(position_cap):
                    manual_max_quote = math.floor(min(cash_cap, position_cap) * 100) / 100
            except (TypeError, ValueError, OverflowError):
                manual_max_quote = None

        return {
            "paper_trading": self.config.exchange.paper_trading,
            "paper_environment": "simulated" if is_fallback_sim else self.config.exchange.paper_environment,
            "fallback_simulated": is_fallback_sim,
            "exchange": self.config.exchange.name,
            "net_worth": round(total_net_worth, 2) if total_net_worth is not None else None,
            "bot_tracked_value": round(total_net_worth, 2) if total_net_worth is not None else None,
            "unconfigured_holdings": unconfigured_holdings,
            "price_failures": price_failures,
            "cash_balance": round(usdt_balance, 2) if usdt_balance is not None else None,
            "account_available": account_available,
            "account_issue": account_issue,
            "initial_balance": self.initial_balance,
            "total_gain_loss": round(total_gain_loss, 2) if total_gain_loss is not None else None,
            "total_gain_loss_pct": round(gain_loss_pct, 2) if gain_loss_pct is not None else None,
            "realized_pnl": round(realized_pnl, 2),
            "total_fees": round(total_fees, 2),
            "unrealized_pnl": round(unrealized_total, 2) if not has_unrealized_error else None,
            "daily_pnl": round(risk._daily_loss, 2),
            "accuracy_pct": round(accuracy_pct, 1),
            "total_trades": len(completed_sells),
            "winners_count": len(winners),
            "losers_count": len(losers),
            "gross_profit": round(gross_profit, 2),
            "gross_loss": round(gross_loss, 2),
            "profit_factor": round(profit_factor, 2) if profit_factor is not None else None,
            "incomplete_trade_accounting": incomplete_count,
            "positions": positions,
            "positions_count": len(positions),
            "manual_demo_available": bool(
                self.config.exchange.paper_trading
                and self.config.exchange.paper_environment == "demo"
                and not is_fallback_sim
                and not risk._is_halted
                and risk.entry_mode() == "ACTIVE"
                and account_available
                and self.bot._last_reconciliation_ok
                and not risk.route_halts()
                and not unresolved_orders
            ),
            "manual_max_quote": manual_max_quote,
            "manual_close_available": bool(
                self.config.exchange.paper_trading
                and not is_fallback_sim
                and account_available
                and self.bot._last_reconciliation_ok
                and not unresolved_orders
            ),
            "configured_symbols": [pair.strip() for pair in self.config.strategy.trading_pairs if pair.strip()],
            "external_close_recovery_available": bool(
                self.config.exchange.paper_trading
                and self.config.exchange.paper_environment == "demo"
                and risk._is_halted and not is_fallback_sim
                and any(p.get("order_id") and p.get("stop_policy", "exchange") == "exchange" and not p.get("stop_order_id") for p in positions.values())
            ),
            "terminal_demo_sell_recovery_available": bool(
                self.config.exchange.paper_trading
                and self.config.exchange.paper_environment == "demo"
                and risk._is_halted and not is_fallback_sim
                and len([p for p in positions.values() if p.get("order_id") and p.get("stop_policy", "exchange") == "exchange" and not p.get("stop_order_id")]) == 1
                and len(unresolved_orders) == 1
                and len(pending_sell_intents) == 1
                and pending_sell_intents[0].get("symbol") in {
                    sym for sym, position in positions.items()
                    if position.get("order_id") and position.get("stop_policy", "exchange") == "exchange" and not position.get("stop_order_id")
                }
            ),
            "closed_trade_accounting_review_available": bool(
                closed_trade_review_candidates
            ),
            "closed_trade_accounting_review_order_ids": [
                {"symbol": item[0], "sell_order_id": str(item[2])}
                for item in closed_trade_review_candidates
            ],
            "latest_signals": self.bot.last_signals,
            "wide_swings_demo": {"closes":len(wide_closes),
                                 "closed_net":round(sum(row["net_pnl"] for row in wide_closes),2)},
            "max_positions": self.config.risk.max_open_positions,
            "risk_per_trade_pct": self.config.risk.max_risk_per_trade,
            "position_size_pct": self.config.risk.position_size_pct,
            "daily_loss_limit_pct": self.config.risk.max_daily_loss_pct,
            "stop_loss_pct": self.config.risk.stop_loss_pct,
            "take_profit_pct": self.config.risk.take_profit_pct,
            "take_profit_managed_by_strategy": self.config.strategy.name in {"macro_donchian_ema72", "dynamic_regime", "macro_trend_pullback", "wide_swings"},
            "strategy_exit_description": (
                "8× modeled stop risk after fees or 48 hours from fill"
                if self.config.strategy.name == "wide_swings" else
                "Completed 1-hour close below EMA36; prior 5-bar swing low stop"
                if self.config.strategy.name == "macro_trend_pullback" else
                "Dynamic paper route: EMA72 candidate exits on a completed 1-hour close below EMA72; 100×ATR target is a distant backstop"
                if self.config.strategy.name == "dynamic_regime" else
                "Completed 1-hour close below EMA72; 100×ATR target is a distant backstop"
                if self.config.strategy.name == "macro_donchian_ema72" else "Fixed take-profit"
            ),
            "regime_filter_enabled": self.config.strategy.regime_filter_enabled,
            "min_trend_adx": self.config.strategy.min_trend_adx,
            "max_atr_pct": self.config.strategy.max_atr_pct,
            "halted": risk._is_halted,
            "halt_reason": risk._halt_reason,
            "manual_resume_block_reason": self._manual_resume_block_reason(
                risk,
                positions,
                account_available=account_available,
                exchange_reconciled=self.bot._last_reconciliation_ok,
                unresolved_orders=unresolved_orders,
                partial_entry_review_symbol=partial_entry_review_symbol,
                fee_review_symbols=fee_review_symbols,
            ),
            "unresolved_orders_count": len(unresolved_orders),
            "route_halts": risk.route_halts(),
            "entry_mode": risk.entry_mode(),
            "exchange_reconciled": self.bot._last_reconciliation_ok,
            "resume_available": risk.entry_mode() == "EXIT_ONLY" and not risk._is_halted and account_available and self.bot._last_reconciliation_ok,
            "manual_resume_available": self._manual_resume_available(
                risk,
                positions,
                account_available=account_available,
                exchange_reconciled=self.bot._last_reconciliation_ok,
                unresolved_orders=unresolved_orders,
                partial_entry_review_symbol=partial_entry_review_symbol,
                fee_review_symbols=fee_review_symbols,
            ),
            "partial_entry_review_symbol": partial_entry_review_symbol,
            "fee_review_symbols": fee_review_symbols,
            "manual_position_policy_recovery_available": bool(
                risk._is_halted
                and self._manual_policy_position_review(risk, positions)
                and account_available
                and self.bot._last_reconciliation_ok
                and not unresolved_orders
            ),
            "manual_operator_positions_present": bool(positions) and all(
                position.get("route", "") == "manual_operator"
                for position in positions.values()
            ),
            "demo_reset_review_available": bool(
                self.config.exchange.paper_trading
                and self.config.exchange.paper_environment == "demo"
                and not is_fallback_sim
                and risk._is_halted
                and (risk._halt_reason.startswith("Daily equity drawdown limit reached:")
                     or RiskManager.is_rolling_drawdown_halt(risk._halt_reason))
                and not positions
                and not unresolved_orders
            ),
            "demo_balance_review_available": bool(
                self.config.exchange.paper_trading
                and self.config.exchange.paper_environment == "demo"
                and not is_fallback_sim
                and risk._is_halted
                and not unresolved_orders
                and "balance mismatch for configured asset " in str(self.bot._last_account_error or "")
            ),
            "demo_balance_review_asset": (
                str(self.bot._last_account_error).split("balance mismatch for configured asset ", 1)[1].split(":", 1)[0]
                if "balance mismatch for configured asset " in str(self.bot._last_account_error or "") else ""
            ),
            "testnet_smoke_attempted": risk.store.read_state("testnet_smoke_trade") is not None,
            "prices": prices,
            "market_summary": market_summary,
            "strategy_name": self.config.strategy.name.upper(),
            "timeframe": self.config.strategy.timeframe,
            "shadow_ledger": self.bot.shadow_ledger.summary(),
            "shadow_ledger_by_candidate": {
                candidate: self.bot.shadow_ledger.summary(candidate)
                for candidate in ("macro_donchian_ema72", "macro_trend_pullback")
            },
            "downtrend_recovery_testnet_enabled": bool(
                self.config.strategy.enable_downtrend_recovery_testnet
            ),
            "trades": trades,
            "duplicate_trade_records_suppressed": raw_trade_count - len(trades),
            "notifications": {
                "enabled": self.config.enable_notifications,
                "telegram": bool(self.config.telegram_bot_token and self.config.telegram_chat_id),
                "email": bool(self.config.enable_notifications and self.config.alert_email and (
                    self.config.smtp_host or getattr(self.config, "resend_api_key", "") or
                    getattr(self.config, "sendgrid_api_key", "")
                )),
                "discord": bool(self.config.discord_webhook_url),
            },
        }

    async def handle_status(self, request):
        try:
            status = await self._get_cached_status()
            # Status is polled during ordinary dashboard use, so this captures
            # account-value history even when the Analytics page is not open.
            self._record_account_value_snapshot(status)
        except Exception as exc:
            error_id = secrets.token_hex(4)
            logger.exception("Dashboard status request failed [%s]", error_id)
            return web.json_response(
                {"error": f"Status request failed ({type(exc).__name__}).", "error_id": error_id},
                status=500,
            )
        if request.get("dashboard_role") == "viewer":
            status = self._viewer_safe_status(status)
        return web.json_response(
            status,
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate, max-age=0",
                "Pragma": "no-cache",
                "Expires": "0",
            }
        )

    async def _get_cached_status(self):
        now = time.time()
        if self._status_cache is not None and (now - self._status_cache_time) < self._status_cache_ttl:
            status = self._status_cache
        else:
            status = await self._get_current_status()
            self._status_cache = status
            self._status_cache_time = now
        return status

    def _record_account_value_snapshot(self, status):
        """Keep a low-frequency history of the bot-tracked Demo account value."""
        value = status.get("net_worth") if isinstance(status, dict) else None
        try:
            value = float(value)
            if not math.isfinite(value) or value < 0 or not status.get("account_available"):
                return
            store = self.bot.risk_manager.store
            latest = store.list_events(limit=1, event_type="account_value_snapshot")
            now = datetime.now(timezone.utc)
            if latest:
                created = latest[0].get("created_at")
                if isinstance(created, str):
                    parsed = datetime.fromisoformat(created.replace("Z", "+00:00"))
                    if parsed.tzinfo is None:
                        parsed = parsed.replace(tzinfo=timezone.utc)
                    age_seconds = (now - parsed.astimezone(timezone.utc)).total_seconds()
                    if 0 <= age_seconds < 3600:
                        return
            store.append_event("account_value_snapshot", {
                "tracked_value": round(value, 2),
                "cash_usdt": self._finite_optional_number(status.get("cash_balance")),
                "realized_pnl": self._finite_optional_number(status.get("realized_pnl")),
                "unrealized_pnl": self._finite_optional_number(status.get("unrealized_pnl")),
                "open_positions": status.get("positions_count", 0),
                "environment": status.get("paper_environment", "unknown"),
                "paper_trading": bool(status.get("paper_trading")),
                "scope": "USDT cash plus bot-tracked open positions",
            })
        except Exception as exc:
            # Analytics must never block account status or trading controls.
            logger.warning("Could not record account value snapshot (%s)", type(exc).__name__)

    @staticmethod
    def _finite_optional_number(value):
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return number if math.isfinite(number) else None

    async def handle_analytics_api(self, request):
        """Return owner-only, fee-aware closed-trade analytics and tracked-value history."""
        try:
            status = await self._get_cached_status()
            self._record_account_value_snapshot(status)
            risk = self.bot.risk_manager
            complete, incomplete_count = _closed_trade_rows(status["trades"])
            by_market: dict[str, dict] = {}
            by_strategy: dict[str, dict] = {}
            for row in complete:
                for bucket, key in (
                    (by_market, row["symbol"]),
                    (by_strategy, row["strategy"]),
                ):
                    item = bucket.setdefault(key, {"trades": 0, "net_pnl": 0.0, "fees": 0.0})
                    item["trades"] += 1
                    item["net_pnl"] += row["net_pnl"]
                    item["fees"] += row["fee"]

            def rounded_breakdown(bucket):
                return {
                    key: {
                        "trades": value["trades"],
                        "net_pnl": round(value["net_pnl"], 2),
                        "fees": round(value["fees"], 2),
                    }
                    for key, value in bucket.items()
                }

            snapshots = []
            current_environment = str(status.get("paper_environment") or "unknown")
            for event in risk.store.list_events(limit=2000, event_type="account_value_snapshot"):
                details = event.get("details") or {}
                if isinstance(details, str):
                    try:
                        details = json.loads(details)
                    except (TypeError, ValueError):
                        details = {}
                if not isinstance(details, dict):
                    continue
                if str(details.get("environment") or "unknown") != current_environment:
                    continue
                if "paper_trading" in details and bool(details.get("paper_trading")) != bool(status.get("paper_trading")):
                    continue
                try:
                    tracked_value = float(details.get("tracked_value"))
                    if not math.isfinite(tracked_value) or tracked_value < 0:
                        continue
                except (TypeError, ValueError, OverflowError):
                    continue
                snapshots.append({
                    "recorded_at": event.get("created_at"),
                    "tracked_value": tracked_value,
                    "cash_usdt": details.get("cash_usdt"),
                    "open_positions": details.get("open_positions"),
                })
            snapshots.sort(key=lambda item: str(item.get("recorded_at") or ""))

            open_pnl_values = [
                position.get("estimated_net_pnl")
                for position in (status.get("positions") or {}).values()
            ]
            try:
                parsed_open_pnl = [float(value) for value in open_pnl_values]
                open_pnl_valid = all(math.isfinite(value) for value in parsed_open_pnl)
            except (TypeError, ValueError, OverflowError):
                parsed_open_pnl, open_pnl_valid = [], False
            open_pnl = (
                round(sum(parsed_open_pnl), 2)
                if open_pnl_valid and len(parsed_open_pnl) == len(open_pnl_values)
                else None
            )
            # Calculate every displayed metric from the exact same allowlisted
            # ledger rows used by the chart. This prevents malformed accounting
            # rows from leaking into headline totals through another summary path.
            pnls = [trade["net_pnl"] for trade in complete]
            winners = [pnl for pnl in pnls if pnl > 0]
            losers = [pnl for pnl in pnls if pnl <= 0]
            gross_profit = sum(winners)
            gross_loss = -sum(losers)
            summary = {
                "total_trades": len(complete),
                "incomplete_trades": incomplete_count,
                "winners": len(winners),
                "losers": len(losers),
                "win_rate": round(len(winners) / len(complete) * 100, 1) if complete else None,
                "total_pnl": round(sum(pnls), 2),
                "total_fees": round(sum(trade["fee"] for trade in complete), 2),
                "avg_net_trade": round(sum(pnls) / len(pnls), 2) if pnls else None,
                "avg_win": round(gross_profit / len(winners), 2) if winners else 0.0,
                "avg_loss": round(sum(losers) / len(losers), 2) if losers else 0.0,
                "gross_profit": round(gross_profit, 2),
                "gross_loss": round(gross_loss, 2),
                "profit_factor": round(gross_profit / gross_loss, 2) if gross_loss > 0 else None,
                "best_trade": round(max(pnls), 2) if pnls else None,
                "worst_trade": round(min(pnls), 2) if pnls else None,
            }
            return web.json_response({
                "summary": summary,
                "closed_trades": complete,
                "entry_sources": attribution(complete),
                "superseded": status.get("duplicate_trade_records_suppressed", 0),
                "demo_buys": (await asyncio.to_thread(recent_buys, risk.store, datetime.now(timezone.utc))
                              if current_environment == "demo" and status.get("paper_trading")
                              and not status.get("fallback_simulated") else None),
                "incomplete_trades": incomplete_count,
                "snapshots": snapshots,
                "by_market": rounded_breakdown(by_market),
                "by_strategy": rounded_breakdown(by_strategy),
                "current": {
                    "tracked_value": status.get("net_worth") if status.get("account_available") else None,
                    "cash_usdt": status.get("cash_balance") if status.get("account_available") else None,
                    "open_net_pnl_estimate": open_pnl,
                    "account_available": bool(status.get("account_available")),
                    "paper_environment": status.get("paper_environment"),
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                },
            }, headers={"Cache-Control": "no-store"})
        except Exception as exc:
            error_id = secrets.token_hex(4)
            logger.exception("Analytics request failed [%s]", error_id)
            return web.json_response(
                {"error": f"Analytics could not be loaded ({type(exc).__name__}).", "error_id": error_id},
                status=503,
                headers={"Cache-Control": "no-store"},
            )

    @staticmethod
    def _viewer_safe_status(status):
        """Return only market and strategy fields suitable for a shared viewer login."""
        status = status if isinstance(status, dict) else {}
        return {
            "viewer_mode": True,
            "paper_trading": bool(status.get("paper_trading")),
            "paper_environment": status.get("paper_environment"),
            "exchange": status.get("exchange"),
            "configured_symbols": status.get("configured_symbols", []),
            "latest_signals": status.get("latest_signals", {}),
            "prices": status.get("prices", {}),
            "strategy_name": status.get("strategy_name"),
            "timeframe": status.get("timeframe"),
            # Strategy and portfolio guardrail settings are safe, read-only context
            # for viewers. Account balances, live holdings, and trade records stay private.
            "max_positions": status.get("max_positions"),
            "risk_per_trade_pct": status.get("risk_per_trade_pct"),
            "position_size_pct": status.get("position_size_pct"),
            "daily_loss_limit_pct": status.get("daily_loss_limit_pct"),
            "stop_loss_pct": status.get("stop_loss_pct"),
            "take_profit_pct": status.get("take_profit_pct"),
            "take_profit_managed_by_strategy": status.get("take_profit_managed_by_strategy"),
            "strategy_exit_description": status.get("strategy_exit_description"),
            "regime_filter_enabled": status.get("regime_filter_enabled"),
            "min_trend_adx": status.get("min_trend_adx"),
            "max_atr_pct": status.get("max_atr_pct"),
            "market_summary": "Viewer mode shows public market and strategy information only.",
            "positions": [],
            "account_available": False,
            "halted": bool(status.get("halted")),
            "entry_mode": "VIEWER",
            "manual_demo_available": False,
            "manual_close_available": False,
            "external_close_recovery_available": False,
            "terminal_demo_sell_recovery_available": False,
            "closed_trade_accounting_review_available": False,
            "demo_reset_review_available": False,
            "demo_balance_review_available": False,
            "demo_balance_review_asset": "",
            "resume_available": False,
            "manual_resume_available": False,
            "testnet_smoke_attempted": False,
        }

    @staticmethod
    def _safe_log_details(event_type, details):
        """Allowlist only display-safe fields; never expose raw order responses or reset snapshots."""
        details = details if isinstance(details, dict) else {}
        if event_type in {
            "dashboard_login_success", "dashboard_login_failed", "dashboard_login_throttled",
            "dashboard_logout", "dashboard_action", "dashboard_page_view", "dashboard_access_denied",
        }:
            safe = {}
            for key, max_len in (
                ("actor_role", 24), ("actor_id", 48), ("session_ref", 24), ("client_ip", 64),
                ("user_agent", 256), ("path", 160), ("method", 12), ("reason", 64),
                ("action", 48), ("symbol", 32), ("side", 8), ("amount", 48),
            ):
                value = details.get(key)
                if isinstance(value, str):
                    safe[key] = value[:max_len]
            status = details.get("response_status")
            if isinstance(status, int):
                safe["response_status"] = status
            if isinstance(details.get("use_stop_loss"), bool):
                safe["use_stop_loss"] = details["use_stop_loss"]
            return safe
        if event_type == "market_check":
            indicators = details.get("indicators", {})
            indicators = indicators if isinstance(indicators, dict) else {}
            votes = details.get("votes", {})
            safe_votes = {}
            if isinstance(votes, dict):
                for name, vote in votes.items():
                    if isinstance(vote, dict):
                        safe_votes[str(name)[:30]] = {
                            "signal": str(vote.get("signal", "HOLD"))[:12],
                            "reason": str(vote.get("reason", ""))[:240],
                        }
            safe_indicators = {}
            for key in (
                "market_regime", "adx", "atr_pct", "volume", "vol_avg20", "ema_trend",
                "consensus_required", "entry_gates", "close", "ema480", "ema72", "ema9",
                "ema20", "ema36", "ema50", "ema200", "rsi", "donchian_high168", "swing_low_5",
                "entry_ready", "exit_ready", "breakout_ready", "max_atr_pct", "rsi_recovery_level", "macro_bullish",
                "pulled_back", "reclaimed", "ema200_24h_slope_pct", "atr",
            ):
                value = indicators.get(key)
                if value is None or isinstance(value, (str, int, float, bool, dict)):
                    safe_indicators[key] = value
            if indicators.get("strategy") is not None:
                safe_indicators["strategy"] = str(indicators["strategy"])[:48]
            router = details.get("regime_router", {})
            router = router if isinstance(router, dict) else {}
            safe_router = {
                key: router.get(key)
                for key in ("status", "regime", "route_state", "entry_route_enabled")
                if isinstance(router.get(key), (str, bool))
            }
            for key in ("route", "candidate_strategy", "selected_strategy", "reason"):
                if router.get(key) is not None:
                    safe_router[key] = str(router[key])[:240]
            raw_regimes = router.get("raw_regimes")
            if isinstance(raw_regimes, list):
                safe_router["raw_regimes"] = [str(value)[:32] for value in raw_regimes[:3]]
            router_indicators = router.get("indicators")
            if isinstance(router_indicators, dict):
                safe_router["indicators"] = {
                    key: router_indicators[key]
                    for key in ("adx", "atr_pct", "close", "ema200", "ema200_24h_slope_pct")
                    if isinstance(router_indicators.get(key), (int, float))
                }
            return {
                "symbol": str(details.get("symbol", ""))[:32],
                "timeframe": str(details.get("timeframe", ""))[:12],
                "candle_timestamp": details.get("candle_timestamp"),
                "signal": str(details.get("signal", "HOLD"))[:12],
                "reason": str(details.get("reason", ""))[:500],
                "confidence": details.get("confidence"),
                "measured_spread_bps": details.get("measured_spread_bps"),
                "top_bid": details.get("top_bid"),
                "top_ask": details.get("top_ask"),
                "spread_sample_status": str(details.get("spread_sample_status", "unknown"))[:32],
                "votes": safe_votes,
                "indicators": safe_indicators,
                "regime_router": safe_router,
            }
        if event_type == "order_status":
            return {
                key: str(details[key])[:80]
                for key in ("symbol", "side", "amount", "state", "filled", "average", "source")
                if details.get(key) is not None
            }
        if event_type == "manual_demo_buy_completed":
            return {
                "symbol": str(details.get("symbol", ""))[:32],
                "entry_price": str(details.get("entry_price", ""))[:80],
                "amount": str(details.get("amount", ""))[:80],
                "stop_protected": bool(details.get("stop_protected", False)),
                "stop_policy": str(details.get("stop_policy", "exchange"))[:32],
                "message": (
                    "Operator-requested Binance Demo buy with no stop loss; account, sizing, and position checks still apply."
                    if details.get("stop_policy") == "operator_no_stop" else
                    "Operator-requested Binance Demo buy; processed through the bot's normal sizing and risk checks."
                ),
            }
        if event_type == "order_reconciled_no_fill":
            return {
                "symbol": str(details.get("symbol", ""))[:32],
                "side": str(details.get("side", ""))[:8],
                "orders_checked": int(details.get("orders_checked", 0) or 0),
                "orders_found": int(details.get("orders_found", 0) or 0),
                "message": "Exchange confirmed the order attempts ended without a fill.",
            }
        if event_type in {"analysis_error", "market_data_issue"}:
            safe = {
                "symbol": str(details.get("symbol", ""))[:32],
                "issue": str(details.get("issue", ""))[:80],
                "error_type": str(details.get("error_type", ""))[:80],
                "available_candles": details.get("available_candles"),
            }
            for key in ("expected_timestamp", "actual_timestamp", "step_ms", "missing_intervals"):
                value = details.get(key)
                if isinstance(value, int) and not isinstance(value, bool):
                    safe[key] = value
            return safe
        if event_type == "risk_halt":
            return {"reason": str(details.get("reason", "Trading halted"))[:500]}
        if event_type in {"demo_account_reset_balance_baselined", "demo_account_reset_reviewed"}:
            return {
                "message": (
                    "Binance Demo balances and drawdown baseline were refreshed after operator review. Trade history was preserved; entries remain paused."
                    if event_type == "demo_account_reset_reviewed" else
                    "Current Binance Demo asset balances were recorded as starting inventory after a fresh flat-account check."
                )
            }
        if event_type == "notification_delivery":
            channel = details.get("channel")
            status = details.get("status")
            category = details.get("category")
            if channel != "email" or status not in {"accepted_by_provider", "accepted_by_smtp", "failed"}:
                return {}
            return {
                "channel": "email",
                "status": status,
                "category": str(category or "trade_update")[:32],
                "message": (
                    "The email provider accepted the message; this does not confirm inbox placement."
                    if status in {"accepted_by_provider", "accepted_by_smtp"} else
                    "The email provider did not accept the message. Check the service logs and mail settings."
                ),
            }
        if event_type == "risk_equity_basis_migrated":
            cleared = details.get("legacy_equity_halt_cleared") is True
            return {
                "managed_equity": details.get("managed_equity"),
                "legacy_equity_halt_cleared": cleared,
                "message": (
                    "Risk baseline now measures USDT cash and bot-tracked positions; the obsolete seed-balance drawdown halt was cleared after clean account reconciliation."
                    if cleared else
                    "Risk baseline now measures USDT cash and bot-tracked positions; an existing safety halt remains active for review."
                ),
            }
        if event_type == "worker_started":
            return {"status": "Background worker started"}
        if event_type == "mode_changed":
            return {
                "mode": str(details.get("mode", ""))[:24],
                "source": str(details.get("source", ""))[:40],
            }
        if event_type in {"protective_stop_placed", "protective_stop_filled", "protective_stop_cancelled", "partial_entry_fill", "partial_exit_reconciled", "protective_stop_balance_rebased_after_review", "dust_balance_rebased", "verified_asset_fee_reconciled", "demo_asset_balance_rebased_after_review", "demo_asset_balance_reviewed"}:
            allowed = ("symbol", "asset", "amount", "filled", "remaining", "stop_price", "average", "dust_amount", "baseline_updated", "baseline_was_missing", "unattributed_balance", "accounting_complete", "previous_baseline", "new_baseline", "account_balance", "expected_balance_before", "tracked_position_balance", "reported_balance", "difference", "verified_fee_amount", "baseline_fee_amount", "position_fee_amount", "position_symbol", "operator_review", "below_minimum_notional", "entries_remain_paused", "positions_preserved", "evidence")
            return {key: str(details[key])[:80] for key in allowed if details.get(key) is not None}
        if event_type == "protective_stop_review_acknowledged":
            return {"message": "Protective-stop review acknowledged after account reconciliation."}
        if event_type == "reconciliation_failed":
            reason = details.get("reason", "")
            prefix = "Exchange reconciliation failed: "
            safe_reasons = (
                "AccountAccessError",
                "ValueError",
                "Paper environment changed while positions or orders exist",
                "New paper account has no valid USDT equity",
                "baseline asset balances are missing while local positions exist",
                "invalid amount precision for configured asset ",
                "unreconciled open order exists on the account",
                "tracked position ",
                "filled stop order quantity is invalid for ",
                "triggered stop for ",
                "filled stop for ",
                "persisted exchange stop for ",
                "balance mismatch for configured asset ",
                "unresolved local order intent exists",
            )
            message = (
                str(reason)[:280]
                if isinstance(reason, str) and reason.startswith(prefix)
                and (reason[len(prefix):] == "AccountAccessError"
                     or reason[len(prefix):] == "ValueError"
                     or reason[len(prefix):].startswith(safe_reasons[2:]))
                else "Account reconciliation failed; new entries remained blocked."
            )
            return {"message": message}
        if event_type == "emergency_stop_review_acknowledged":
            return {"message": "Emergency-stop review acknowledged."}
        if event_type == "testnet_smoke_trade_completed":
            recovered = details.get("recovered_from_saved_result") is True
            return {
                "symbol": str(details.get("symbol", ""))[:32],
                "amount": str(details.get("amount", ""))[:80],
                "buy_price": str(details.get("buy_price", ""))[:80],
                "sell_price": str(details.get("sell_price", ""))[:80],
                "entry_fee_quote": str(details.get("entry_fee_quote", ""))[:80],
                "exit_fee_quote": str(details.get("exit_fee_quote", ""))[:80],
                "accounting_complete": bool(details.get("accounting_complete", False)),
                "pnl_net_fees": str(details.get("pnl_net_fees", ""))[:80],
                "message": (
                    "Recovered from the saved completed Testnet check; excluded from strategy performance."
                    if recovered else
                    "Testnet order-path check completed; excluded from strategy performance."
                ),
            }
        if event_type == "testnet_reset_recovery":
            return {"message": "Testnet state reset was recorded; review the operator recovery notes."}
        return {}

    @staticmethod
    def _manual_policy_position_review(risk, positions):
        """Whether the stale strategy-profile halt concerns manual positions only."""
        reason = getattr(risk, "_halt_reason", "")
        position_values = positions.values() if isinstance(positions, dict) else positions
        position_values = list(position_values or [])
        return bool(
            reason.startswith("Existing position uses a different exit policy")
            and position_values
            and all(
                (position.get("route", "") if isinstance(position, dict)
                 else getattr(position, "route", "")) == "manual_operator"
                for position in position_values
            )
        )

    @staticmethod
    def _manual_resume_available(risk, positions, *, account_available, exchange_reconciled, unresolved_orders,
                                 partial_entry_review_symbol=None, fee_review_symbols=()):
        """Expose review only when its guarded recovery conditions are met."""
        reason = getattr(risk, "_halt_reason", "")
        # A stop-fill review is specifically the guarded path for reconciling
        # its final account balance; it must be available when that balance
        # currently fails the ordinary readiness check.
        stop_review = reason.startswith("Exchange stop filled")
        position_values = positions.values() if isinstance(positions, dict) else positions
        position_values = list(position_values or [])
        manual_policy_review = WebDashboard._manual_policy_position_review(risk, positions)
        operator_positions_only = bool(position_values) and all(
            (position.get("route", "") if isinstance(position, dict)
             else getattr(position, "route", "")) == "manual_operator"
            for position in position_values
        )
        return bool(
            getattr(risk, "_is_halted", False)
            and RiskManager.is_reviewed_clear_halt(reason)
            and (not position_values or manual_policy_review or operator_positions_only
                 or partial_entry_review_symbol or fee_review_symbols)
            and not unresolved_orders
            and account_available
            and (exchange_reconciled or stop_review)
        )

    @staticmethod
    def _manual_resume_block_reason(risk, positions, *, account_available, exchange_reconciled, unresolved_orders,
                                    partial_entry_review_symbol=None, fee_review_symbols=()):
        """Explain which safety condition keeps operator review unavailable."""
        if not getattr(risk, "_is_halted", False):
            return ""
        reason = getattr(risk, "_halt_reason", "")
        if not RiskManager.is_reviewed_clear_halt(reason):
            return "This safety halt cannot be cleared from the dashboard. Trading remains paused; check the alert and service logs."
        if unresolved_orders:
            return f"{len(unresolved_orders)} order record(s) still need confirmation. Select Reconcile orders only; it sends no order and keeps entries paused."
        if not account_available:
            return "The Binance account balance could not be read. Run an account check and confirm the account connection before reviewing the halt."
        stop_review = reason.startswith("Exchange stop filled")
        if not exchange_reconciled and not stop_review:
            return "Binance account reconciliation has not passed. Select Reconcile orders only; it sends no order and keeps entries paused."
        if partial_entry_review_symbol or fee_review_symbols:
            return ""
        position_values = positions.values() if isinstance(positions, dict) else positions
        position_values = list(position_values or [])
        operator_positions_only = bool(position_values) and all(
            (position.get("route", "") if isinstance(position, dict)
             else getattr(position, "route", "")) == "manual_operator"
            for position in position_values
        )
        if position_values and not operator_positions_only and not WebDashboard._manual_policy_position_review(risk, positions):
            return "A bot-managed position is still open. Review it on Positions; the bot keeps monitoring it while new entries stay paused."
        return "The safety review is not available yet. Refresh the dashboard and run an account check; entries remain paused."

    @staticmethod
    def _summarize_market_activity(market_events, audit_events, *, now=None, cap=200):
        """Summarize the last 24 hours of strategy checks without implying orders."""
        now = now or datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        cutoff = now - timedelta(hours=24)

        def event_time(item):
            try:
                value = str(item.get("created_at", "")).replace("Z", "+00:00")
                occurred_at = datetime.fromisoformat(value)
                if occurred_at.tzinfo is None:
                    occurred_at = occurred_at.replace(tzinfo=timezone.utc)
                return occurred_at.astimezone(timezone.utc)
            except (OverflowError, TypeError, ValueError):
                return None

        recent_market = [
            event for event in market_events
            if (occurred_at := event_time(event)) is not None and occurred_at >= cutoff
        ]
        recent_audit = [
            event for event in audit_events
            if (occurred_at := event_time(event)) is not None and occurred_at >= cutoff
        ]
        signal_counts = {name: 0 for name in ("BUY", "SELL", "HOLD", "OTHER")}
        vote_counts = {name: {vote: 0 for vote in ("BUY", "SELL", "HOLD")} for name in ("ema", "rsi", "macd")}
        blocked_by_gate = {}
        blocked_checks = 0
        no_consensus = 0
        all_votes_hold = 0

        for event in recent_market:
            details = event.get("details") or {}
            signal = str(details.get("signal", "HOLD")).upper()
            signal_counts[signal if signal in signal_counts else "OTHER"] += 1
            reason = str(details.get("reason", "")).lower()
            no_consensus += reason.startswith("no consensus")
            votes = details.get("votes") if isinstance(details.get("votes"), dict) else {}
            normalized_votes = []
            for indicator in vote_counts:
                vote = votes.get(indicator, {})
                vote = str(vote.get("signal", "HOLD")).upper() if isinstance(vote, dict) else "HOLD"
                if vote not in vote_counts[indicator]:
                    vote = "HOLD"
                vote_counts[indicator][vote] += 1
                normalized_votes.append(vote)
            all_votes_hold += bool(normalized_votes) and all(vote == "HOLD" for vote in normalized_votes)

            gates = (details.get("indicators") or {}).get("entry_gates", {})
            failed_gates = []
            if isinstance(gates, dict):
                failed_gates = [
                    name for name, gate in gates.items()
                    if isinstance(gate, dict)
                    and gate.get("enabled") is True
                    and gate.get("relevant_to_current_buy") is True
                    and gate.get("passed") is False
                ]
            if failed_gates:
                blocked_checks += 1
                for name in failed_gates:
                    blocked_by_gate[name] = blocked_by_gate.get(name, 0) + 1

        return {
            "window_hours": 24,
            "checks": len(recent_market),
            "capped": len(market_events) >= cap,
            "signals": signal_counts,
            "votes": vote_counts,
            "no_consensus": no_consensus,
            "all_votes_hold": all_votes_hold,
            "buy_setups_blocked": blocked_checks,
            "blocked_by_gate": blocked_by_gate,
            "analysis_issues": sum(event.get("event_type") in {"analysis_error", "market_data_issue"} for event in recent_audit),
            "reconciliation_failures": sum(event.get("event_type") == "reconciliation_failed" for event in recent_audit),
        }

    async def handle_logs_api(self, request):
        try:
            try:
                limit = int(request.query.get("limit", "100"))
            except (TypeError, ValueError):
                limit = 100
            limit = max(1, min(limit, 100))
            store = self.bot.risk_manager.store
            # Fetch enough history to cover a full 24-hour window for the
            # configured universe (a burst can exceed the old 200-event cap).
            summary_market_events = store.list_events(1000, event_type="market_check")
            # Security audit records have a dedicated, operator-only feed and
            # must never crowd out the bot's decisions or safety events here.
            summary_audit_events = [
                event for event in store.list_events(5000, exclude_event_type="market_check")
                if event.get("event_type") not in DASHBOARD_AUDIT_EVENT_TYPES
            ]
            market_events = summary_market_events[:limit]
            audit_events = summary_audit_events[:limit]
            market_summary = self._summarize_market_activity(
                summary_market_events, summary_audit_events, cap=1000
            )

            def event_order(item):
                try:
                    value = str(item.get("created_at", "")).replace("Z", "+00:00")
                    occurred_at = datetime.fromisoformat(value)
                    if occurred_at.tzinfo is None:
                        occurred_at = occurred_at.replace(tzinfo=timezone.utc)
                    return occurred_at.timestamp()
                except (OverflowError, TypeError, ValueError):
                    return 0.0

            events = sorted(market_events + audit_events, key=event_order, reverse=True)
            if request.get("dashboard_role") == "viewer":
                public_event_types = {"market_check", "worker_started", "analysis_error", "market_data_issue"}
                events = [event for event in events if event.get("event_type") in public_event_types]
                market_summary = {
                    key: value for key, value in market_summary.items()
                    if key not in {"reconciliation_failures"}
                }
            payload = [{
                "id": item["id"],
                "type": item["event_type"],
                "created_at": item["created_at"],
                "details": self._safe_log_details(item["event_type"], item["details"]),
            } for item in events[:limit * 2]]
            return web.json_response({"events": payload, "limit": limit, "market_summary": market_summary})
        except Exception as exc:
            error_id = secrets.token_hex(4)
            logger.exception("Dashboard activity log request failed [%s]", error_id)
            return web.json_response(
                {"error": f"Activity log request failed ({type(exc).__name__}).", "error_id": error_id},
                status=500,
            )

    async def handle_access_logs_api(self, request):
        """Return sanitized dashboard sign-ins, access, and action records."""
        try:
            try:
                limit = int(request.query.get("limit", "100"))
            except (TypeError, ValueError):
                limit = 100
            limit = max(1, min(limit, 200))
            store = self.bot.risk_manager.store
            events = []
            for event_type in DASHBOARD_AUDIT_EVENT_TYPES:
                events.extend(store.list_events(limit, event_type=event_type))
            events.sort(key=self._log_event_order, reverse=True)
            payload = [{
                "id": item["id"],
                "type": item["event_type"],
                "created_at": item["created_at"],
                "details": self._safe_log_details(item["event_type"], item["details"]),
            } for item in events[:limit]]
            return web.json_response({"events": payload, "limit": limit})
        except Exception as exc:
            error_id = secrets.token_hex(4)
            logger.exception("Dashboard access audit request failed [%s]", error_id)
            return web.json_response(
                {"error": f"Access log request failed ({type(exc).__name__}).", "error_id": error_id},
                status=500,
            )

    @staticmethod
    def _log_event_order(item):
        try:
            value = str(item.get("created_at", "")).replace("Z", "+00:00")
            occurred_at = datetime.fromisoformat(value)
            if occurred_at.tzinfo is None:
                occurred_at = occurred_at.replace(tzinfo=timezone.utc)
            return occurred_at.timestamp()
        except (OverflowError, TypeError, ValueError):
            return 0.0

    async def handle_candles(self, request):
        """Return recent OHLCV data for the dashboard chart."""
        symbol = request.query.get("symbol", "").strip()
        timeframe = request.query.get("timeframe", self.config.strategy.timeframe)
        allowed_timeframes = {"15m", "1h", "4h", "1d"}
        allowed_symbols = {s.strip() for s in self.config.strategy.trading_pairs}
        if symbol not in allowed_symbols:
            return web.json_response({"error": "Choose a configured trading pair."}, status=400)
        if timeframe not in allowed_timeframes:
            return web.json_response({"error": "Unsupported chart timeframe."}, status=400)
        loop = asyncio.get_event_loop()
        exchange = self.bot.exchange
        try:
            candles = await loop.run_in_executor(
                None, exchange.fetch_ohlcv, symbol, timeframe, 100
            )
        except Exception as exc:
            error_id = secrets.token_hex(4)
            logger.exception("Chart candle fetch failed for %s (%s) [%s]", symbol, timeframe, error_id)
            return web.json_response(
                {"error": f"Candle fetch failed ({type(exc).__name__}).", "error_id": error_id},
                status=502, headers={"Cache-Control": "no-store"},
            )
        if not candles:
            return web.json_response(
                {"error": f"No candles returned for {symbol} ({timeframe})."}, status=502,
                headers={"Cache-Control": "no-store"},
            )
        # In paper Demo/Testnet mode, candles are deliberately fetched from
        # Binance's public Spot market-data client. Use that same client for
        # the chart quote so its headline price cannot silently come from a
        # different paper-account endpoint. Live mode uses the configured
        # Binance client for both candles and quote.
        public_feed = getattr(exchange, "market_data_exchange", None) is not None
        try:
            if public_feed:
                chart_price = await loop.run_in_executor(
                    None, exchange.get_public_market_data_price, symbol
                )
                price_source = "Binance Spot public market data"
            else:
                chart_price = await loop.run_in_executor(
                    None, exchange.get_current_price, symbol
                )
                price_source = "Configured Binance Spot market data"
        except Exception as exc:
            error_id = secrets.token_hex(4)
            logger.exception("Chart price fetch failed for %s [%s]", symbol, error_id)
            return web.json_response(
                {"error": f"Price fetch failed ({type(exc).__name__}; reference {error_id}).", "error_id": error_id},
                status=502, headers={"Cache-Control": "no-store"},
            )
        return web.json_response({
            "symbol": symbol,
            "timeframe": timeframe,
            "price": chart_price,
            "price_source": price_source,
            "candles": [
                {"time": int(c[0]), "open": float(c[1]), "high": float(c[2]),
                 "low": float(c[3]), "close": float(c[4]), "volume": float(c[5])}
                for c in candles if len(c) >= 6
            ],
        }, headers={"Cache-Control": "no-store"})

    async def handle_run_cycle(self, request):
        if not self._is_valid_origin(request):
            return web.json_response({"error": "Same-origin request required."}, status=403)
        self._status_cache = None
        loop = asyncio.get_event_loop()
        try:
            await loop.run_in_executor(None, self.bot.run_once)
            status = await self._get_current_status()
            return web.json_response(status)
        except Exception as exc:
            error_id = secrets.token_hex(4)
            logger.exception("Manual dashboard cycle failed [%s]", error_id)
            return web.json_response(
                {"error": f"Manual cycle failed ({type(exc).__name__}; reference {error_id}).", "error_id": error_id},
                status=500,
            )

    async def handle_reconcile_orders_only(self, request):
        """Check saved exchange orders without running strategy or placing orders."""
        if not self._is_valid_origin(request):
            return web.json_response({"error": "Same-origin request required."}, status=403)
        self._status_cache = None
        loop = asyncio.get_running_loop()
        success, message = await loop.run_in_executor(None, self.bot.reconcile_orders_only)
        return web.json_response({
            "success": success,
            "entry_mode": self.bot.risk_manager.entry_mode(),
            "message": message,
        }, status=200 if success else 409)

    async def handle_exit_only(self, request):
        if not self._is_valid_origin(request):
            return web.json_response({"error": "Same-origin request required."}, status=403)
        self._status_cache = None
        loop = asyncio.get_event_loop()
        success, message = await loop.run_in_executor(None, self.bot.pause_entries)
        return web.json_response({
            "success": success,
            "entry_mode": self.bot.risk_manager.entry_mode(),
            "message": message,
        }, status=200 if success else 503)

    async def handle_resume_entries(self, request):
        if not self._is_valid_origin(request):
            return web.json_response({"error": "Same-origin request required."}, status=403)
        self._status_cache = None
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        loop = asyncio.get_event_loop()
        manual_review_confirmed = isinstance(payload, dict) and payload.get("manual_review_confirmed") is True
        success, message = await loop.run_in_executor(
            None, self.bot.resume_entries, manual_review_confirmed
        )
        return web.json_response({
            "success": success,
            "entry_mode": self.bot.risk_manager.entry_mode(),
            "message": message,
        }, status=200 if success else 409)

    async def handle_demo_reset_review(self, request):
        if not self._is_valid_origin(request):
            return web.json_response({"error": "Same-origin request required."}, status=403)
        self._status_cache = None
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict) or payload.get("demo_reset_confirmed") is not True:
            return web.json_response({"success": False, "message": "Confirm that Binance Demo was reset before reviewing it."}, status=400)
        loop = asyncio.get_event_loop()
        success, message = await loop.run_in_executor(None, self.bot.review_demo_account_reset)
        return web.json_response({
            "success": success,
            "entry_mode": self.bot.risk_manager.entry_mode(),
            "message": message,
        }, status=200 if success else 409)

    async def handle_demo_balance_review(self, request):
        if not self._is_valid_origin(request):
            return web.json_response({"error": "Same-origin request required."}, status=403)
        self._status_cache = None
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict) or payload.get("balance_review_confirmed") is not True:
            return web.json_response({"success": False, "message": "Confirm the Binance Demo balance review first."}, status=400)
        asset = payload.get("asset")
        if not isinstance(asset, str):
            return web.json_response({"success": False, "message": "Select the mismatched asset and refresh the account check."}, status=400)
        loop = asyncio.get_event_loop()
        success, message = await loop.run_in_executor(None, self.bot.review_demo_balance_mismatch, asset)
        return web.json_response({
            "success": success,
            "entry_mode": self.bot.risk_manager.entry_mode(),
            "message": message,
        }, status=200 if success else 409)

    async def handle_clear_route_halts(self, request):
        if not self._is_valid_origin(request):
            return web.json_response({"error": "Same-origin request required."}, status=403)
        self._status_cache = None
        loop = asyncio.get_event_loop()
        success, message = await loop.run_in_executor(None, self.bot.clear_route_loss_halts)
        return web.json_response({
            "success": success,
            "route_halts": self.bot.risk_manager.route_halts(),
            "message": message,
        }, status=200 if success else 409)

    async def handle_emergency_stop(self, request):
        if not self._is_valid_origin(request):
            return web.json_response({"error": "Same-origin request required."}, status=403)
        self._status_cache = None
        loop = asyncio.get_event_loop()
        success, message = await loop.run_in_executor(None, self.bot.emergency_stop)
        status = 200 if success else 503
        return web.json_response({"success": success, "message": message}, status=status)

    async def handle_close_position(self, request):
        if not self._is_valid_origin(request):
            return web.json_response({"error": "Same-origin request required."}, status=403)
        try:
            payload = await request.json()
        except Exception:
            payload = None
        symbol = payload.get("symbol") if isinstance(payload, dict) else None
        if not isinstance(symbol, str) or not symbol.strip() or len(symbol) > 32:
            return web.json_response({"success": False, "message": "Choose a valid open market."}, status=400)
        allow_loss_close = payload.get("allow_loss_close", False) if isinstance(payload, dict) else False
        if not isinstance(allow_loss_close, bool):
            return web.json_response({"success": False, "message": "Invalid loss-close confirmation."}, status=400)

        self._status_cache = None
        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(
            None, self.bot.close_position_manually, symbol.strip(), allow_loss_close
        )
        self._status_cache = None
        status = 200 if result.get("success") else 409
        return web.json_response(result, status=status)

    async def handle_manual_demo_buy(self, request):
        if not self._is_valid_origin(request):
            return web.json_response({"success": False, "message": "Same-origin request required."}, status=403)
        try:
            payload = await request.json()
        except Exception:
            payload = None
        if not isinstance(payload, dict):
            return web.json_response({"success": False, "message": "Order request failed: body is not valid JSON."}, status=400)
        symbol = payload.get("symbol")
        request_id = payload.get("request_id")
        use_stop_loss = payload.get("use_stop_loss", True)
        use_take_profit = payload.get("use_take_profit", True)
        require_bot_buy_signal = payload.get("require_bot_buy_signal", False)
        allow_correlated_manual = payload.get("allow_correlated_manual", False)
        custom_quote_amount = payload.get("custom_quote_amount")
        if not isinstance(symbol, str) or not symbol.strip() or len(symbol) > 32:
            return web.json_response({"success": False, "message": "Choose a valid configured market."}, status=400)
        if payload.get("confirmed") is not True:
            return web.json_response({"success": False, "message": "Confirm the Demo order before sending it."}, status=400)
        if not isinstance(use_stop_loss, bool):
            return web.json_response({"success": False, "message": "Choose whether to use a stop loss."}, status=400)
        if not isinstance(use_take_profit, bool):
            return web.json_response({"success": False, "message": "Choose whether to use a take-profit target."}, status=400)
        if not isinstance(require_bot_buy_signal, bool):
            return web.json_response({"success": False, "message": "Choose whether the active strategy must confirm a BUY."}, status=400)
        if not isinstance(allow_correlated_manual, bool):
            return web.json_response({"success": False, "message": "Confirm correlated exposure for this Demo buy."}, status=400)
        if custom_quote_amount is not None:
            if isinstance(custom_quote_amount, bool):
                return web.json_response({"success": False, "message": "Enter a spend amount in USDT."}, status=400)
            try:
                custom_quote_amount = float(custom_quote_amount)
            except (TypeError, ValueError, OverflowError):
                return web.json_response({"success": False, "message": "Enter a valid spend amount in USDT."}, status=400)
            if not math.isfinite(custom_quote_amount) or custom_quote_amount <= 0:
                return web.json_response({"success": False, "message": "Enter a spend amount greater than zero."}, status=400)
        self._status_cache = None
        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(
            None, self.bot.manual_demo_buy, symbol.strip(), request_id, use_stop_loss,
            require_bot_buy_signal, custom_quote_amount, use_take_profit, allow_correlated_manual,
        )
        self._status_cache = None
        status = 200 if result.get("success") else 409
        return web.json_response(result, status=status)

    async def handle_reconcile_external_close(self, request):
        if not self._is_valid_origin(request):
            return web.json_response({"error": "Same-origin request required."}, status=403)
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        symbol = payload.get("symbol")
        if payload.get("terminal_sell") is True:
            if not isinstance(symbol, str) or len(symbol) > 32:
                return web.json_response({"success": False, "message": "Choose a valid configured market."}, status=400)
            self._status_cache = None
            loop = asyncio.get_event_loop()
            result = await loop.run_in_executor(None, self.bot.reconcile_terminal_demo_sell, symbol)
            self._status_cache = None
            return web.json_response(result, status=200 if result.get("success") else 409)
        buy_id = payload.get("buy_order_id")
        sell_id = payload.get("sell_order_id")
        if not all(isinstance(v, str) and len(v) <= 32 for v in (symbol, buy_id, sell_id)):
            return web.json_response({"success": False, "message": "Enter the market and both Binance order numbers."}, status=400)
        self._status_cache = None
        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(None, self.bot.reconcile_external_close, symbol, buy_id, sell_id)
        self._status_cache = None
        return web.json_response(result, status=200 if result.get("success") else 409)

    async def handle_reconcile_closed_trade(self, request):
        if not self._is_valid_origin(request):
            return web.json_response({"error": "Same-origin request required."}, status=403)
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"success": False, "message": "Choose a closed trade to review."}, status=400)
        symbol = payload.get("symbol") if isinstance(payload, dict) else None
        sell_order_id = payload.get("sell_order_id") if isinstance(payload, dict) else None
        if (not isinstance(symbol, str) or len(symbol) > 32
                or not isinstance(sell_order_id, str) or not sell_order_id.isdigit()
                or len(sell_order_id) > 32):
            return web.json_response({"success": False, "message": "Choose a valid closed trade."}, status=400)
        self._status_cache = None
        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(
            None, self.bot.reconcile_closed_external_trade, symbol, sell_order_id,
        )
        self._status_cache = None
        return web.json_response(result, status=200 if result.get("success") else 409)

    async def handle_testnet_smoke_trade(self, request):
        if not self._is_valid_origin(request):
            return web.json_response({"error": "Same-origin request required."}, status=403)
        if not self.config.exchange.paper_trading or self.config.exchange.paper_environment != "testnet":
            return web.json_response({"error": "This one-time smoke trade is available only on Binance Spot Testnet."}, status=403)
        self._status_cache = None
        loop = asyncio.get_event_loop()
        try:
            result = await loop.run_in_executor(None, self.bot.run_testnet_smoke_trade)
            return web.json_response(result)
        except Exception as exc:
            logger.error("Testnet smoke trade did not complete (%s)", type(exc).__name__)
            return web.json_response({"error": f"Smoke trade did not complete ({type(exc).__name__}); inspect the service logs."}, status=409)

    async def handle_test_notification(self, request):
        if not self._is_valid_origin(request):
            return web.json_response({"error": "Same-origin request required."}, status=403)
        if not self.config.enable_notifications:
            return web.json_response({
                "success": False,
                "message": "Notifications are disabled in the service settings.",
            }, status=409)

        channels = []
        if self.config.telegram_bot_token and self.config.telegram_chat_id:
            channels.append("Telegram")
        if self.config.alert_email and (
            getattr(self.config, "resend_api_key", "") or getattr(self.config, "sendgrid_api_key", "") or
            self.config.smtp_host
        ):
            channels.append("Email/SMS")
        if self.config.discord_webhook_url:
            channels.append("Discord")

        if not channels:
            return web.json_response({
                "success": False,
                "message": "No notification channels configured. Add Resend or SendGrid HTTPS email, SMTP email, Telegram, or Discord settings in Railway variables."
            }, status=400)

        loop = asyncio.get_event_loop()
        test_msg = (
            "🔔 *Trading Bot Alert Test*\n"
            "This is a test notification from your Trading Lab surveillance dashboard.\n"
            f"Active channels: {', '.join(channels)}"
        )
        try:
            result = await loop.run_in_executor(
                None,
                lambda: self.bot.send_notification(test_msg, subject="🔔 Trading Bot Alert Test")
            )
            channel_results = result.get("channels", {}) if isinstance(result, dict) else {}
            failed = [name for name, status in channel_results.items() if status == "failed"]
            if failed:
                return web.json_response({
                    "success": False,
                    "message": f"The test alert was not accepted by: {', '.join(failed)}. Check the email alert status in Logs and the Railway mail settings.",
                    "channels": channel_results,
                }, status=502)
            descriptions = [
                "Email accepted by its provider (inbox delivery is not guaranteed)"
                if name == "email" and status in {"accepted_by_provider", "accepted_by_smtp"}
                else f"{name.title()} accepted"
                for name, status in channel_results.items()
            ]
            return web.json_response({
                "success": bool(channel_results),
                "message": "; ".join(descriptions) if descriptions else "No alert channel accepted the test message.",
                "channels": channel_results,
            })
        except Exception as exc:
            logger.error("Dashboard test notification failed (%s)", type(exc).__name__)
            return web.json_response({
                "success": False,
                "message": "Notification test failed. Check service logs for the sanitized error type.",
            }, status=500)

    async def handle_account_diagnostic(self, request):
        loop = asyncio.get_event_loop()
        diag = await loop.run_in_executor(None, self.bot.exchange.diagnose_account_access)
        return web.json_response(diag)

    async def handle_trades_summary(self, request):
        """Realized PnL, total fees, and per-symbol/strategy breakdowns."""
        try:
            risk = self.bot.risk_manager
            summary = risk.get_performance_summary()
            by_symbol: dict[str, dict] = {}
            by_strategy: dict[str, dict] = {}
            for row in risk.trade_ledger():
                net_pnl = row.get("net_pnl")
                if not row.get("accounting_complete") or net_pnl is None:
                    continue
                fee = float(row.get("fee") or 0.0)
                for bucket, key in (
                    (by_symbol, row.get("symbol") or "?"),
                    (by_strategy, row.get("strategy") or "?"),
                ):
                    entry = bucket.setdefault(key, {"trades": 0, "net_pnl": 0.0, "fees": 0.0})
                    entry["trades"] += 1
                    entry["net_pnl"] += float(net_pnl)
                    entry["fees"] += fee

            def _round(bucket):
                return {
                    key: {
                        "trades": value["trades"],
                        "net_pnl": round(value["net_pnl"], 2),
                        "fees": round(value["fees"], 2),
                    }
                    for key, value in bucket.items()
                }

            return web.json_response({
                "summary": summary,
                "by_symbol": _round(by_symbol),
                "by_strategy": _round(by_strategy),
            })
        except Exception as exc:
            error_id = secrets.token_hex(4)
            logger.exception("Trade summary request failed [%s]", error_id)
            return web.json_response(
                {"error": f"Trade summary failed ({type(exc).__name__}; reference {error_id}).", "error_id": error_id},
                status=500,
            )

    async def handle_trades_export(self, request):
        """Download the reconciled closed-trade ledger as CSV."""
        try:
            csv_text = self.bot.risk_manager.trade_ledger_csv()
        except Exception as exc:
            error_id = secrets.token_hex(4)
            logger.exception("Trade export failed [%s]", error_id)
            return web.json_response(
                {"error": f"Trade export failed ({type(exc).__name__}; reference {error_id}).", "error_id": error_id},
                status=500,
            )
        filename = f"trades-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.csv"
        return web.Response(
            text=csv_text,
            content_type="text/csv",
            charset="utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "no-store",
            },
        )

    def run(self):
        print(f"\n🚀 Trading Bot Web Dashboard launching on port {self.port}...")
        web.run_app(self.app, host=self.host, port=self.port)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Trading Bot Web Dashboard")
    parser.add_argument("--port", type=int, default=None, help="Port to listen on (default: $PORT or 5000)")
    args = parser.parse_args()

    dashboard = WebDashboard(port=args.port)
    dashboard.run()
