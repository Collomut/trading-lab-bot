"""
Trading Bot Engine — the main loop that ties everything together.

This is the orchestrator that:
  1. Fetches real-time market data
  2. Runs strategy analysis with a fixed 50 EMA trend & volume filter
  3. Checks risk management rules (with ATR & break-even protection)
  4. Executes trades when conditions are met
  5. Monitors open positions for trailing stop-loss / take-profit
  6. Dispatches notifications (Console + File + optional Telegram)
"""

import logging
import logging.handlers
import html
import time
import json
import os
import math
import threading
import hashlib
import re
from decimal import Decimal, InvalidOperation
import numpy as np
import urllib.request
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

from config import BotConfig
from exchange import AccountAccessError, ExchangeConnector, PostOnlyOrderRejected
from strategies import (
    DowntrendRsiRecoveryTestnetStrategy, MacroTrendPullbackStrategy, get_strategy, ohlcv_to_dataframe,
    Signal, TradeSignal,
)
from risk_manager import RiskManager, TradeRecord
from shadow_strategy import CANDIDATE_ID, evaluate_shadow_candidate
from regime_router import evaluate_regime_router
from shadow_ledger import ShadowLedger
import wide_swings

logger = logging.getLogger("bot.engine")
ESTIMATED_TAKER_FEE_RATE = 0.001
MAX_MANUAL_BUY_CASH_FRACTION = Decimal("0.10")


def manual_order_error_message(exc: Exception, *, stage: str) -> str:
    """Give a useful, credential-safe cause without reflecting raw API text."""
    if isinstance(exc, AccountAccessError):
        return str(exc)
    name = type(exc).__name__
    if isinstance(exc, ValueError):
        known_validation_errors = {
            "Invalid top of book": "Market order book data is invalid.",
            "Invalid order-book depth": "Market depth data is invalid.",
            "account balance snapshot is unavailable": "The latest Binance Demo balance snapshot is missing.",
            "USDT account balance is invalid": "Binance Demo returned an invalid USDT balance.",
        }
        if str(exc) in known_validation_errors:
            return known_validation_errors[str(exc)]
    known = {
        "InsufficientFunds": "Binance Demo rejected the order: not enough available USDT.",
        "InvalidOrder": "Binance Demo rejected the order: its quantity or market rules are invalid.",
        "BadSymbol": "Binance Demo does not recognize this market.",
        "AuthenticationError": "Binance Demo rejected account authentication.",
        "PermissionDenied": "Binance Demo denied the required account permission.",
        "RateLimitExceeded": "Binance Demo rate-limited the request.",
        "RequestTimeout": "Binance Demo did not answer before the request timed out.",
        "NetworkError": "The service could not reach Binance Demo.",
        "ExchangeNotAvailable": "Binance Demo is temporarily unavailable.",
    }
    message = known.get(name)
    if message:
        return f"{message} Check Logs for the order event."
    safe_code = re.search(r"\((-?\d{3,6})\)", str(exc))
    if safe_code:
        return f"{stage} failed with Binance error {safe_code.group(1)}. Check Logs for the order event."
    return f"{stage} failed ({name}). Check Logs for the exact order event; do not retry if its status is unknown."


class TradingBot:
    """
    Main trading bot engine.

    Runs in a continuous loop, analyzing markets and executing trades
    according to the configured strategy and risk management rules.
    """

    def __init__(self, config: BotConfig):
        self.config = config
        self.exchange = ExchangeConnector(config.exchange)
        self.strategy = get_strategy(
            config.strategy.name,
            regime_filter_enabled=config.strategy.regime_filter_enabled,
            min_trend_adx=config.strategy.min_trend_adx,
            max_atr_pct=config.strategy.max_atr_pct,
            ema72_max_atr_pct=config.strategy.ema72_max_atr_pct,
        )
        self.downtrend_recovery_strategy = DowntrendRsiRecoveryTestnetStrategy(
            rsi_recovery_level=getattr(
                config.strategy, "downtrend_rsi_recovery_level", 25.0
            )
        )
        self.risk_manager = RiskManager(config.risk, persistence_dir=config.data_dir)
        # Route new safety halts into the notification system. RiskManager calls
        # this only when a halt is newly raised or its reason changes.
        self.risk_manager.on_halt = self._notify_safety_halt
        self.shadow_ledger = ShadowLedger(self.risk_manager.store)
        if config.strategy.name == "wide_swings" and any(
            pos.route != "manual_operator" and pos.exit_policy != "wide_swings"
            for pos in self.risk_manager.open_positions.values()
        ):
            self.risk_manager.halt("Previous strategy position requires review before Wide Swings entries")
        if (config.strategy.name in {"macro_donchian_ema72", "dynamic_regime", "macro_trend_pullback"} and any(
                position.route != "manual_operator"
                and position.exit_policy not in {"ema72_signal", "downtrend_rsi_recovery", "ema36_signal"}
                for position in self.risk_manager.open_positions.values()
        )):
            self.risk_manager.halt(
                "Existing position uses a different exit policy; keep its matching profile active or close and reconcile the Demo sell before reviewing and resuming"
            )
        self.is_running = False
        self._cycle_count = 0
        self._cycle_lock = threading.Lock()
        self.last_signals = {}
        self._last_analyzed_candle = {}
        self._analysis_error_states = {}
        self._last_reconciliation_ok = False
        self._last_account_balance = None
        self._last_account_error = ""
        self._last_reconciliation_alert_signature = None
        self._setup_logging()
        self._setup_trade_log()

    def _setup_logging(self):
        """Configure logging to file and console."""
        log_dir = Path(self.config.data_dir)
        log_dir.mkdir(parents=True, exist_ok=True)
        self.config.log_file = str(log_dir / Path(self.config.log_file).name)

        bot_logger = logging.getLogger("bot")
        bot_logger.setLevel(getattr(logging, self.config.log_level))

        # Console handler
        if not bot_logger.handlers:
            console = logging.StreamHandler()
            console.setLevel(logging.INFO)
            console_fmt = logging.Formatter(
                "%(asctime)s │ %(levelname)-7s │ %(message)s",
                datefmt="%H:%M:%S"
            )
            console.setFormatter(console_fmt)
            bot_logger.addHandler(console)

            # File handler with size-based rotation so a long-running worker
            # cannot fill the persistent volume.
            file_handler = logging.handlers.RotatingFileHandler(
                self.config.log_file, encoding="utf-8",
                maxBytes=10 * 1024 * 1024, backupCount=3,
            )
            file_handler.setLevel(logging.DEBUG)
            file_fmt = logging.Formatter(
                "%(asctime)s │ %(name)-15s │ %(levelname)-7s │ %(message)s"
            )
            file_handler.setFormatter(file_fmt)
            bot_logger.addHandler(file_handler)

    def _setup_trade_log(self):
        """Setup a separate JSON trade log for record keeping."""
        log_dir = Path(self.config.data_dir)
        self.trade_log_path = log_dir / "trades.jsonl"

    def _log_trade(self, trade_data: dict):
        """Persist trade history to PostgreSQL when enabled and keep a volume copy."""
        trade_data["timestamp"] = datetime.now(timezone.utc).isoformat()
        append_trade = getattr(self.risk_manager.store, "append_trade", None)
        if callable(append_trade):
            append_trade(trade_data)
        with open(self.trade_log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(trade_data, allow_nan=False) + "\n")

    def _log_closed_trade(self, record, reason: str, exit_price: float, order_id: str = ""):
        """Persist every confirmed position close with full attribution."""
        if not record:
            return
        exit_order_id = str(order_id or "").strip()
        self._log_trade({
            "action": "SELL",
            "symbol": record.symbol,
            "price": exit_price,
            "amount": record.amount,
            "entry_price": record.entry_price,
            "entry_time": record.entry_time,
            "pnl": record.pnl,
            "pnl_pct": record.pnl_pct,
            "fee": record.fee,
            "accounting_complete": record.accounting_complete,
            # Closed-trade rows are keyed by the closing order. The TradeRecord
            # can still hold the opening order ID until this confirmed exit is
            # durably logged; keep the runtime cache consistent with that row.
            "order_id": exit_order_id or str(record.order_id or ""),
            "reason": reason,
            "strategy": record.strategy,
            "route": record.route,
            "regime": record.regime,
            "r_multiple": record.r_multiple,
            "simulated": record.simulated,
        })
        if exit_order_id:
            record.order_id = exit_order_id

    def _send_telegram_notification(self, message: str):
        """Send notification to Telegram bot."""
        if not (self.config.telegram_bot_token and self.config.telegram_chat_id):
            return False
        try:
            url = f"https://api.telegram.org/bot{self.config.telegram_bot_token}/sendMessage"
            payload = {
                "chat_id": self.config.telegram_chat_id,
                "text": message,
                "parse_mode": "Markdown",
            }
            data = urllib.parse.urlencode(payload).encode("utf-8")
            req = urllib.request.Request(url, data=data)
            urllib.request.urlopen(req, timeout=5)
            logger.info("Telegram notification dispatched successfully")
            return True
        except Exception:
            logger.debug("Telegram notification delivery failed (details suppressed)")
            return False

    def _send_email_notification(self, subject: str, message: str):
        """Send an email or carrier SMS notification via SMTP (multipart plain text + HTML)."""
        if not self.config.alert_email:
            return False
        if getattr(self.config, "resend_api_key", ""):
            return self._send_resend_email_notification(subject, message)
        if getattr(self.config, "sendgrid_api_key", ""):
            return self._send_sendgrid_email_notification(subject, message)
        if not self.config.smtp_host:
            return False
        try:
            import smtplib
            from email.mime.multipart import MIMEMultipart
            from email.mime.text import MIMEText

            clean_message = (
                message.replace("*", "")
                .replace("`", "")
            )

            # Build a styled HTML card for email readers
            lines = [l.strip() for l in clean_message.strip().split("\n") if l.strip()]
            title = lines[0] if lines else "Trading Alert"
            details = lines[1:]

            is_buy = "BUY" in title.upper()
            is_profit = "+" in clean_message and ("P&L" in clean_message or "PROFIT" in clean_message)
            badge_color = "#2e7d32" if (is_buy or is_profit) else "#c62828"

            rows_html = "".join(
                f"<tr><td style='padding:8px 12px;border-bottom:1px solid #eee;color:#555;'>{html.escape(l.split(':', 1)[0])}</td>"
                f"<td style='padding:8px 12px;border-bottom:1px solid #eee;font-weight:600;color:#111;text-align:right;'>{html.escape(l.split(':', 1)[1].strip()) if ':' in l else ''}</td></tr>"
                for l in details
            )

            html_body = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;background-color:#F7F4EE;margin:0;padding:24px 12px;color:#222;">
  <div style="max-width:520px;margin:0 auto;background:#ffffff;border:1px solid #dcd7cc;border-radius:10px;padding:24px;box-shadow:0 2px 10px rgba(0,0,0,0.04);">
    <div style="display:inline-block;padding:5px 12px;border-radius:4px;background:{badge_color};color:#ffffff;font-size:12px;font-weight:bold;letter-spacing:0.5px;margin-bottom:16px;">
      {html.escape(title)}
    </div>
    <table style="width:100%;border-collapse:collapse;margin:12px 0 20px;font-size:14px;">
      {rows_html}
    </table>
    <div style="padding-top:16px;border-top:1px solid #eee;font-size:12px;color:#777;display:flex;justify-content:space-between;align-items:center;">
      <span>Automated Trading Bot</span>
      <a href="https://trial-production-7ce1.up.railway.app" style="color:#6d4c41;text-decoration:none;font-weight:600;">Open Dashboard &rarr;</a>
    </div>
  </div>
</body>
</html>"""

            msg = MIMEMultipart("alternative")
            sender = self.config.smtp_user or "trading-bot@railway.internal"
            msg["Subject"] = subject
            msg["From"] = sender
            msg["To"] = self.config.alert_email

            part_plain = MIMEText(clean_message, "plain", "utf-8")
            part_html = MIMEText(html_body, "html", "utf-8")
            msg.attach(part_plain)
            msg.attach(part_html)

            recipients = [addr.strip() for addr in self.config.alert_email.split(",") if addr.strip()]
            if not recipients:
                return False

            if self.config.smtp_port == 465:
                server = smtplib.SMTP_SSL(self.config.smtp_host, self.config.smtp_port, timeout=10)
            else:
                server = smtplib.SMTP(self.config.smtp_host, self.config.smtp_port, timeout=10)
                # Never fall back to sending SMTP credentials over a cleartext
                # connection when STARTTLS negotiation fails.
                server.starttls()

            if self.config.smtp_user and self.config.smtp_password:
                server.login(self.config.smtp_user, self.config.smtp_password)

            refused = server.sendmail(sender, recipients, msg.as_string())
            if refused:
                logger.warning("Email alert was refused for %s recipient(s)", len(refused))
                return False
            try:
                server.quit()
            except Exception:
                logger.debug("SMTP connection did not close cleanly after accepting email")
            logger.info("Email alert dispatched to %s", self.config.alert_email)
            return True
        except Exception as e:
            # SMTP exceptions can include server addresses and authentication
            # details. Keep diagnostics useful without logging exception text.
            logger.warning("Failed to send email notification (%s)", type(e).__name__)
            return False

    def _send_resend_email_notification(self, subject: str, message: str):
        """Send email over HTTPS where outbound SMTP is unavailable."""
        api_key = getattr(self.config, "resend_api_key", "")
        sender = getattr(self.config, "alert_email_from", "")
        if not api_key or not sender or not self.config.alert_email:
            logger.warning("Resend email is configured incompletely (sender or recipient missing)")
            return False
        try:
            clean_message = message.replace("*", "").replace("`", "")
            lines = [line.strip() for line in clean_message.strip().split("\n") if line.strip()]
            title = lines[0] if lines else "Trading Alert"
            rows_html = "".join(
                f"<tr><td style='padding:8px 12px;border-bottom:1px solid #eee;color:#555;'>{html.escape(line.split(':', 1)[0])}</td>"
                f"<td style='padding:8px 12px;border-bottom:1px solid #eee;font-weight:600;color:#111;text-align:right;'>{html.escape(line.split(':', 1)[1].strip()) if ':' in line else ''}</td></tr>"
                for line in lines[1:]
            )
            html_body = (
                '<!DOCTYPE html><html><head><meta charset="utf-8"></head>'
                '<body style="font-family:Arial,sans-serif;background:#f7f4ee;margin:0;padding:24px 12px;color:#222">'
                '<div style="max-width:520px;margin:0 auto;background:#fff;border:1px solid #ddd;border-radius:10px;padding:24px">'
                f'<strong>{html.escape(title)}</strong><table style="width:100%;border-collapse:collapse;margin:12px 0">{rows_html}</table>'
                '<p style="border-top:1px solid #eee;padding-top:16px;font-size:12px;color:#777">Automated Trading Bot</p>'
                '</div></body></html>'
            )
            recipients = [address.strip() for address in self.config.alert_email.split(",") if address.strip()]
            if not recipients:
                return False
            payload = json.dumps({
                "from": sender, "to": recipients, "subject": subject,
                "text": clean_message, "html": html_body,
            }).encode("utf-8")
            request = urllib.request.Request(
                "https://api.resend.com/emails", data=payload,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                    "User-Agent": "TradingLab/1.0",
                }, method="POST",
            )
            with urllib.request.urlopen(request, timeout=10) as response:
                if not 200 <= response.status < 300:
                    logger.warning("Resend did not accept email (HTTP %s)", response.status)
                    return False
            logger.info("Email alert accepted by Resend for %s recipient(s)", len(recipients))
            return True
        except urllib.error.HTTPError as exc:
            # Provider response bodies may contain addresses or configuration; never log them.
            logger.warning("Resend did not accept email (HTTP %s)", exc.code)
            return False
        except Exception as exc:
            logger.warning("Failed to send email notification via Resend (%s)", type(exc).__name__)
            return False

    def _send_sendgrid_email_notification(self, subject: str, message: str):
        """Send email via SendGrid's HTTPS API; supports verified single senders."""
        api_key = getattr(self.config, "sendgrid_api_key", "")
        sender = getattr(self.config, "alert_email_from", "")
        if not api_key or not sender or not self.config.alert_email:
            logger.warning("SendGrid email is configured incompletely (sender or recipient missing)")
            return False
        try:
            clean_message = message.replace("*", "").replace("`", "")
            lines = [line.strip() for line in clean_message.strip().split("\n") if line.strip()]
            title = lines[0] if lines else "Trading Alert"
            rows_html = "".join(
                f"<tr><td style='padding:8px 12px;border-bottom:1px solid #eee;color:#555;'>{html.escape(line.split(':', 1)[0])}</td>"
                f"<td style='padding:8px 12px;border-bottom:1px solid #eee;font-weight:600;color:#111;text-align:right;'>{html.escape(line.split(':', 1)[1].strip()) if ':' in line else ''}</td></tr>"
                for line in lines[1:]
            )
            html_body = (
                '<!DOCTYPE html><html><head><meta charset="utf-8"></head>'
                '<body style="font-family:Arial,sans-serif;background:#f7f4ee;margin:0;padding:24px 12px;color:#222">'
                '<div style="max-width:520px;margin:0 auto;background:#fff;border:1px solid #ddd;border-radius:10px;padding:24px">'
                f'<strong>{html.escape(title)}</strong><table style="width:100%;border-collapse:collapse;margin:12px 0">{rows_html}</table>'
                '<p style="border-top:1px solid #eee;padding-top:16px;font-size:12px;color:#777">Automated Trading Bot</p>'
                '</div></body></html>'
            )
            recipients = [address.strip() for address in self.config.alert_email.split(",") if address.strip()]
            if not recipients:
                return False
            payload = json.dumps({
                "personalizations": [{"to": [{"email": address} for address in recipients]}],
                "from": {"email": sender, "name": "Trading Lab"},
                "subject": subject,
                "content": [
                    {"type": "text/plain", "value": clean_message},
                    {"type": "text/html", "value": html_body},
                ],
            }).encode("utf-8")
            request = urllib.request.Request(
                "https://api.sendgrid.com/v3/mail/send", data=payload,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                    "User-Agent": "TradingLab/1.0",
                }, method="POST",
            )
            with urllib.request.urlopen(request, timeout=10) as response:
                if response.status != 202:
                    logger.warning("SendGrid did not accept email (HTTP %s)", response.status)
                    return False
            logger.info("Email alert accepted by SendGrid for %s recipient(s)", len(recipients))
            return True
        except urllib.error.HTTPError as exc:
            # Do not log provider response bodies; they may echo addresses or configuration.
            logger.warning("SendGrid did not accept email (HTTP %s)", exc.code)
            return False
        except Exception as exc:
            logger.warning("Failed to send email notification via SendGrid (%s)", type(exc).__name__)
            return False

    def _send_discord_notification(self, message: str):
        """Send a notification to Discord webhook for instant push notifications."""
        if not self.config.discord_webhook_url:
            return False
        try:
            payload = json.dumps({"content": message}).encode("utf-8")
            req = urllib.request.Request(
                self.config.discord_webhook_url,
                data=payload,
                headers={"Content-Type": "application/json", "User-Agent": "CryptoTradingBot/1.0"}
            )
            urllib.request.urlopen(req, timeout=5)
            logger.info("Discord webhook notification dispatched")
            return True
        except Exception as e:
            # urllib errors can echo the full webhook URL, which contains its
            # bearer credential. Never write that URL to application logs.
            logger.warning("Failed to send Discord webhook notification (%s)", type(e).__name__)
            return False

    def send_notification(self, message: str, subject: str = "Trading Bot Alert"):
        """Send notifications to all configured channels (Telegram, Email/SMS, Discord)."""
        if not self.config.enable_notifications:
            return {"enabled": False, "channels": {}}

        results = {}
        if self.config.telegram_bot_token and self.config.telegram_chat_id:
            results["telegram"] = "accepted" if self._send_telegram_notification(message) else "failed"
        email_provider = (
            "resend" if getattr(self.config, "resend_api_key", "")
            else "sendgrid" if getattr(self.config, "sendgrid_api_key", "")
            else "smtp" if self.config.smtp_host else None
        )
        email_configured = bool(email_provider and self.config.alert_email)
        email_accepted = self._send_email_notification(subject, message)
        if email_configured:
            results["email"] = "accepted_by_provider" if email_accepted else "failed"
        if self.config.discord_webhook_url:
            results["discord"] = "accepted" if self._send_discord_notification(message) else "failed"
        if email_configured:
            store = getattr(getattr(self, "risk_manager", None), "store", None)
            if store is not None:
                try:
                    store.append_event("notification_delivery", {
                        "channel": "email",
                        "status": results["email"],
                        "category": self._notification_category(subject),
                        "provider": email_provider,
                    })
                except Exception:
                    logger.debug("Could not record email notification status")
        return {"enabled": True, "channels": results}

    @staticmethod
    def _notification_category(subject: str) -> str:
        title = str(subject).upper()
        if "SAFETY HALT" in title:
            return "safety_halt"
        if "BUY SETUP" in title:
            return "buy_setup"
        return "trade_update"

    def _send_notification_background(self, message: str, subject: str):
        """Dispatch noncritical email/push alerts off the trading-cycle thread."""
        if not getattr(self.config, "enable_notifications", False):
            return
        worker = threading.Thread(
            target=self.send_notification,
            args=(message,),
            kwargs={"subject": subject},
            name="trading-notification",
            daemon=True,
        )
        worker.start()

    def _notify_safety_halt(self, reason: str):
        """Send a concise account-safety alert without exposing exchange secrets."""
        environment = getattr(self.config.exchange, "paper_environment", "unknown")
        mode = "Demo" if self.config.exchange.paper_trading else "Live"
        timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        message = (
            "SAFETY HALT ACTIVE — NEW ENTRIES BLOCKED\n"
            f"Environment: Binance {mode} ({environment})\n"
            f"Time: {timestamp}\n"
            f"What happened: {str(reason)[:500]}\n"
            "What this means: the bot has stopped opening new positions.\n"
            "Next step: review the dashboard and reconcile the exchange account before resuming."
        )
        self._send_notification_background(message, "Trading Bot Safety Halt")

    def _notify_buy_setup(self, signal: TradeSignal):
        """Alert once per completed-candle BUY setup; this does not imply an order."""
        indicators = signal.indicators if isinstance(signal.indicators, dict) else {}
        timeframe = str(getattr(self.config.strategy, "timeframe", "unknown"))
        strategy = str(indicators.get("strategy") or self.config.strategy.name)
        route = str(indicators.get("route") or indicators.get("selected_strategy") or strategy)
        price = indicators.get("close")
        try:
            confidence = float(signal.confidence)
            if not math.isfinite(confidence):
                confidence = 0.0
        except (TypeError, ValueError, OverflowError):
            confidence = 0.0
        message = (
            "BUY SETUP DETECTED — NO ORDER CONFIRMED\n"
            f"Pair: {signal.symbol}\n"
            f"Timeframe: {timeframe}\n"
            f"Strategy: {strategy}\n"
            f"Route: {route}\n"
            f"Confidence: {confidence:.0%}\n"
            f"Last completed candle close: {price if price is not None else 'unavailable'}\n"
            f"Reason: {str(signal.reason)[:500]}\n"
            "This is a strategy setup alert, not a trade confirmation. Risk, account, and order checks may still block the entry."
        )
        self._send_notification_background(message, f"BUY Setup: {signal.symbol}")

    def _analyze_wide_swings(self, symbol):
        stamp = self.strategy.cutoff - wide_swings.HOUR
        if self._last_analyzed_candle.get(symbol) == stamp:
            return
        signal = self.strategy.signals[symbol]
        if symbol in self.risk_manager.open_positions:
            signal = TradeSignal(Signal.HOLD, symbol, 0., "Monitoring existing spot position", signal.indicators)
        elif signal.signal == Signal.BUY and int(time.time()*1000)-self.strategy.cutoff > wide_swings.ENTRY_WINDOW:
            signal = TradeSignal(Signal.HOLD, symbol, 0., "Rebound passed the five-minute entry window", signal.indicators)
        self._last_analyzed_candle[symbol] = stamp
        self.last_signals[symbol] = {
            "signal":signal.signal.value, "reason":signal.reason, "confidence":signal.confidence,
            "indicators":signal.indicators, "timestamp":datetime.now(timezone.utc).isoformat(),
        }
        self.risk_manager.store.append_event("market_check", {
            **self.last_signals[symbol], "symbol":symbol, "timeframe":"1h", "candle_timestamp":stamp,
        })
        if signal.signal == Signal.BUY:
            key = f"wide-swings:{signal.indicators['settlement_ms']}"
            if self.risk_manager.store.is_known_client_order(self._client_order_id(symbol,"buy",key)):
                return
            try:
                self._notify_buy_setup(signal)
            except Exception:
                logger.warning("Wide Swings alert unavailable for %s", symbol)
            self._handle_buy_signal(signal, key)

    def analyze_market(self, symbol: str):
        """
        Analyze a single trading pair and potentially execute a trade.
        """
        if getattr(self.config.strategy, "name", "") == "wide_swings":
            return self._analyze_wide_swings(symbol)
        # Fetch market data
        ohlcv = self.exchange.fetch_closed_ohlcv(
            symbol,
            self.config.strategy.timeframe,
            self.config.strategy.lookback_candles
        )

        if not ohlcv or len(ohlcv) < 30:
            available = len(ohlcv) if ohlcv else 0
            gap_issues = getattr(self.exchange, "_candle_sequence_issues", {})
            gap_details = gap_issues.get(symbol, {}) if isinstance(gap_issues, dict) else {}
            issue = "candle_sequence_gap" if gap_details else "insufficient_candles"
            issue_state = f"{issue}:{gap_details.get('expected_timestamp')}:{gap_details.get('actual_timestamp')}"
            if self._analysis_error_states.get(symbol) != issue_state:
                try:
                    self.risk_manager.store.append_event("market_data_issue", {
                        "symbol": symbol, "issue": issue, "available_candles": available,
                        **gap_details,
                    })
                except Exception:
                    logger.exception("Could not record insufficient market data for %s", symbol)
            self._analysis_error_states[symbol] = issue_state
            logger.warning(f"Insufficient data for {symbol} ({available} candles)")
            return
        self._analysis_error_states.pop(symbol, None)

        candle_timestamp = int(ohlcv[-1][0])
        if self._last_analyzed_candle.get(symbol) == candle_timestamp:
            logger.debug("Skipping duplicate closed candle for %s at %s", symbol, candle_timestamp)
            return

        # Capture observable execution conditions for each completed-candle
        # decision, including HOLDs. This is diagnostic only and never gates an
        # entry; the actual pre-trade spread/depth check still runs at order time.
        top_bid = top_ask = measured_spread_bps = None
        spread_sample_status = "unavailable"
        try:
            ticker = self.exchange.get_ticker(symbol)
            if isinstance(ticker, dict):
                bid, ask = ticker.get("bid"), ticker.get("ask")
                if bid is not None and ask is not None:
                    bid, ask = float(bid), float(ask)
                    if math.isfinite(bid) and math.isfinite(ask) and 0 < bid <= ask:
                        mid = (bid + ask) / 2.0
                        top_bid, top_ask = bid, ask
                        measured_spread_bps = round((ask - bid) / mid * 10000.0, 2)
                        spread_sample_status = "ok"
                    else:
                        spread_sample_status = "invalid_book"
        except (TypeError, ValueError, OverflowError):
            spread_sample_status = "invalid_book"
        except Exception as ticker_exc:
            # Do not let optional telemetry interfere with strategy analysis.
            logger.debug("Could not sample order-book spread for %s (%s)", symbol, type(ticker_exc).__name__)

        # Classify before selecting a strategy. Dynamic mode enables the EMA72
        # candidate in stable uptrends and the separately risk-capped recovery
        # experiment in stable downtrends. Both routes are Testnet-only.
        strategy_name = str(getattr(self.config.strategy, "name", "combined")).strip().lower()
        dynamic_mode = strategy_name == "dynamic_regime"
        router_observation = {"status": "unavailable", "regime": "uncertain",
                              "route": "no_validated_strategy", "entry_route_enabled": False,
                              "reason": "The hourly regime router is unavailable; new entries are disabled in dynamic mode."}
        if self.config.strategy.timeframe == "1h":
            try:
                router_observation = evaluate_regime_router(
                    ohlcv,
                    strategy_name,
                    enable_downtrend_recovery=getattr(
                        self.config.strategy, "enable_downtrend_recovery_testnet", False
                    ),
                )
            except Exception as exc:
                logger.warning("Regime routing unavailable for %s (%s)", symbol, type(exc).__name__)
                router_observation["reason"] = f"The market-regime check failed ({type(exc).__name__}); new entries are disabled."
                router_observation["reason_code"] = f"router_error_{type(exc).__name__}"[:64]

        # Convert to DataFrame and run the selected strategy once per candle.
        df = ohlcv_to_dataframe(ohlcv)
        has_position = symbol in getattr(self.risk_manager, "open_positions", {})
        ema72_profile = strategy_name in {"macro_donchian_ema72", "dynamic_regime"}
        pullback_profile = strategy_name == "macro_trend_pullback"
        open_position = getattr(self.risk_manager, "open_positions", {}).get(symbol)
        if dynamic_mode and open_position and open_position.exit_policy == "downtrend_rsi_recovery":
            signal = self.downtrend_recovery_strategy.analyze(df, symbol, in_position=True)
        elif dynamic_mode and not has_position and not router_observation.get("entry_route_enabled", False):
            reason = str(router_observation.get("reason") or "No validated strategy for this regime.")
            signal = TradeSignal(
                Signal.HOLD, symbol, 0.0, f"No entry strategy selected · {reason}",
                {
                    "strategy": "dynamic_regime",
                    "selected_strategy": None,
                    "regime": router_observation.get("regime", "uncertain"),
                },
            )
        elif dynamic_mode and not has_position and router_observation.get("selected_strategy") == "downtrend_rsi_recovery_testnet":
            signal = self.downtrend_recovery_strategy.analyze(df, symbol, in_position=False)
        elif ema72_profile or pullback_profile:
            # Existing positions always use the exit policy selected at entry,
            # even after a regime change. The router only governs flat-symbol entries.
            signal = self.strategy.analyze(df, symbol, in_position=has_position)
        else:
            signal = self.strategy.analyze(df, symbol)
        if isinstance(signal.indicators, dict):
            signal.indicators.setdefault("regime", router_observation.get("regime", ""))
            signal.indicators.setdefault("route", router_observation.get("route", ""))
        self._last_analyzed_candle[symbol] = candle_timestamp
        self.last_signals[symbol] = {
            "signal": signal.signal.value,
            "reason": signal.reason,
            "confidence": signal.confidence,
            "indicators": signal.indicators,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

        self.last_signals[symbol]["regime_router"] = router_observation

        # Research-only observer. It reads the closed raw candles separately
        # and is never routed to the active strategy or the order handlers.
        shadow = {"candidate_id": CANDIDATE_ID, "signal": "HOLD", "status": "unavailable"}
        try:
            shadow = evaluate_shadow_candidate(ohlcv)
        except Exception as exc:
            # A shadow-data failure must not affect active analysis or execution.
            shadow = {
                "candidate_id": CANDIDATE_ID,
                "signal": "HOLD",
                "status": f"error_{type(exc).__name__}"[:48],
            }

        # Score the candidate after the shadow position has processed the
        # current bar's modeled fills and protective exits.
        try:
            if ema72_profile or pullback_profile:
                candidate = "macro_donchian_ema72" if ema72_profile else "macro_trend_pullback"
                self.shadow_ledger.advance(
                    candidate, symbol, ohlcv[-1],
                    lambda in_position: self.strategy.analyze(df, symbol, in_position=in_position),
                    target_atr_multiple=getattr(self.config.strategy, "ema72_take_profit_atr_multiple", 100.0),
                )
        except Exception as exc:
            logger.debug("Shadow ledger advance failed for %s (%s)", symbol, type(exc).__name__)

        # Persist one explainable record per newly completed candle, including HOLDs.
        # Audit failure must not change strategy or order behavior.
        try:
            indicators = signal.indicators if isinstance(signal.indicators, dict) else {}
            vote_details = {}
            raw_votes = indicators.get("strategy_votes", {})
            if isinstance(raw_votes, dict):
                for name, vote in raw_votes.items():
                    if isinstance(vote, dict):
                        vote_details[str(name)[:30]] = {
                            "signal": str(vote.get("signal", "HOLD"))[:12],
                            "reason": str(vote.get("reason", ""))[:240],
                        }
            indicator_details = {}
            for key in (
                "market_regime", "adx", "atr_pct", "volume", "vol_avg20", "ema_trend",
                "consensus_required", "entry_gates", "close", "ema480", "ema72",
                "ema20", "rsi", "donchian_high168", "swing_low_5", "entry_ready", "exit_ready",
                "breakout_ready", "max_atr_pct", "rsi_recovery_level", "strategy",
            ):
                value = indicators.get(key)
                if value is None or isinstance(value, (str, int, float, bool, dict)):
                    indicator_details[key] = value
            self.risk_manager.store.append_event("market_check", {
                "symbol": symbol,
                "timeframe": self.config.strategy.timeframe,
                "candle_timestamp": candle_timestamp,
                "signal": signal.signal.value,
                "reason": str(signal.reason)[:500],
                "confidence": round(float(signal.confidence), 4),
                "measured_spread_bps": measured_spread_bps,
                "top_bid": top_bid,
                "top_ask": top_ask,
                "spread_sample_status": spread_sample_status,
                "votes": vote_details,
                "indicators": indicator_details,
                "shadow": shadow,
                "regime_router": router_observation,
            })
        except Exception:
            logger.exception("Could not persist market decision for %s", symbol)

        if signal.signal != Signal.HOLD:
            logger.info(str(signal))

        if signal.signal == Signal.BUY:
            # One alert per completed candle (the analyzer deduplicates candles).
            # This is informational and explicitly does not confirm an order.
            try:
                self._notify_buy_setup(signal)
            except Exception as exc:
                logger.warning("Could not dispatch BUY setup alert (%s)", type(exc).__name__)

        # Execute based on signal
        try:
            if signal.signal == Signal.BUY:
                self._handle_buy_signal(signal, candle_timestamp)
            elif signal.signal == Signal.SELL:
                self._handle_sell_signal(signal, candle_timestamp)
        except Exception:
            self.risk_manager.halt("Signal execution failed; operator reconciliation required")
            logger.exception("Signal execution failed for %s; trading halted", symbol)

    @staticmethod
    def _client_order_id(symbol: str, side: str, decision_key: str) -> str:
        """Stable retry key within Binance's client-order-id length limit."""
        digest = hashlib.sha256(f"{symbol}|{side}|{decision_key}".encode()).hexdigest()[:28]
        return f"cb{digest}"

    def _submit_market_order(self, symbol: str, side: str, amount, decision_key: str):
        """Journal before POST and persist every known/ambiguous exchange outcome."""
        amount_decimal = Decimal(str(amount))
        if not amount_decimal.is_finite() or amount_decimal <= 0:
            raise ValueError("Order amount must be a finite positive decimal")
        client_id = self._client_order_id(symbol, side, str(decision_key))
        request = {"symbol": symbol, "side": side, "amount": format(amount_decimal, "f"),
                   "source": "manual" if str(decision_key).startswith("dashboard-manual-") else "bot"}
        if side == "sell":
            position = self.risk_manager.open_positions.get(symbol)
            if position is not None:
                # Durable entry context lets recovery rebuild a confirmed close
                # if the worker stops after saving position removal but before
                # its SELL ledger row. This snapshot is evidence only; recovery
                # still requires an exact terminal Binance order and an account
                # balance check.
                request["position_snapshot"] = position.to_dict()
        self.risk_manager.store.create_order_intent(
            client_id, symbol, side, format(amount_decimal, "f"),
            request,
        )
        self.risk_manager.store.update_order(client_id, "SUBMITTED")
        try:
            submit = self.exchange.place_market_buy if side == "buy" else self.exchange.place_market_sell
            order = submit(symbol, format(amount_decimal, "f"), client_id)
        except Exception as submit_error:
            self.risk_manager.store.update_order(client_id, "UNKNOWN")
            try:
                order = self.exchange.fetch_order_by_client_id(client_id, symbol)
                if not order:
                    raise RuntimeError("order was not returned by reconciliation")
            except Exception as reconcile_error:
                raise RuntimeError("Order submission outcome remains unknown; operator reconciliation required") from submit_error
        if not order:
            self.risk_manager.store.update_order(client_id, "REJECTED", response={"result": "rejected_without_order"})
            self.risk_manager.store.mark_order_applied(client_id)
            self.risk_manager.halt(f"{side.title()} order was rejected for {symbol}; operator review required")
            return None, client_id
        raw_status = str(order.get("status", "")).lower()
        filled = order.get("filled") or 0
        filled_decimal = Decimal(str(filled))
        state = {
            "closed": "FILLED", "open": "OPEN", "new": "OPEN",
            "partially_filled": "PARTIALLY_FILLED", "canceled": "CANCELED",
            "rejected": "REJECTED", "expired": "EXPIRED",
        }.get(raw_status, "UNKNOWN")
        if state in {"OPEN", "PARTIALLY_FILLED"}:
            # Market orders should finish quickly. Cancel any remaining
            # quantity and re-read the exchange state before a caller treats
            # the order as terminal or places another sell/stop order.
            order_id = str(order.get("id") or "")
            if not order_id:
                state = "UNKNOWN"
            else:
                self.exchange.cancel_order(order_id, symbol)
                try:
                    order = self.exchange.fetch_order(order_id, symbol)
                    raw_status = str(order.get("status", "")).lower()
                    filled = order.get("filled") or 0
                    filled_decimal = Decimal(str(filled))
                    state = {
                        "closed": "FILLED", "open": "OPEN", "new": "OPEN",
                        "partially_filled": "PARTIALLY_FILLED", "canceled": "CANCELED",
                        "rejected": "REJECTED", "expired": "EXPIRED",
                    }.get(raw_status, "UNKNOWN")
                except Exception:
                    state = "UNKNOWN"
            if state in {"OPEN", "PARTIALLY_FILLED"} and filled_decimal > 0:
                state = "PARTIALLY_FILLED"
        if state in {"FILLED", "CANCELED", "EXPIRED"} and Decimal(str(filled)) > 0 and Decimal(str(filled)) < amount_decimal * Decimal("0.99999999"):
            state = "PARTIAL_CLOSED"
        average = order.get("average") or order.get("price")
        self.risk_manager.store.update_order(
            client_id, state, exchange_order_id=order.get("id"),
            filled=filled, average=average, response=order,
        )
        return order, client_id

    @staticmethod
    def _quote_sample(book, attempt, started_ms, received_ms):
        """Decision-time book only. An observed ask is never an assumed fill."""
        row = {"attempt": attempt, "requested_ms": started_ms, "received_ms": received_ms}
        try:
            bid, bid_size = book["bids"][0][:2]
            ask, ask_size = book["asks"][0][:2]
            values = [float(v) for v in (bid, bid_size, ask, ask_size)]
            if all(math.isfinite(v) and v > 0 for v in values) and values[0] < values[2]:
                row.update(zip(("bid", "bid_size", "ask", "ask_size"), values))
                if type(book.get("timestamp")) is int and book["timestamp"] > 0:
                    row["exchange_ms"] = book["timestamp"]
        except (KeyError, IndexError, ValueError, TypeError, OverflowError):
            pass
        return row

    def _post_only_limit_chase_buy(self, symbol: str, amount, decision_key: str, *, max_requotes: int = 5):
        """Maker-first BUY entry using a post-only limit chase (zero taker fee).

        Posts a post-only limit at the current best bid and, while unfilled,
        cancels and re-quotes one touch higher, up to `max_requotes` times or
        until the book moves beyond the configured `max_slippage_bps` cap, at
        which point the entry is aborted with no fill. Never crosses the spread,
        so the taker fee and spread-crossing slippage are eliminated.

        Mirrors `_submit_market_order`'s intent journal and reconciliation so an
        ambiguous exchange outcome still fails closed to operator review. Returns
        `(order, client_id)` like `_submit_market_order`, where `order` is None
        when the entry was aborted.
        """
        amount_decimal = Decimal(str(amount))
        if not amount_decimal.is_finite() or amount_decimal <= 0:
            raise ValueError("Order amount must be a finite positive decimal")
        client_id = self._client_order_id(symbol, "buy", str(decision_key))
        self.risk_manager.store.create_order_intent(
            client_id, symbol, "buy", format(amount_decimal, "f"),
            {"symbol": symbol, "side": "buy", "amount": format(amount_decimal, "f"), "post_only": True,
             "source": "manual" if str(decision_key).startswith("dashboard-manual-") else "bot"},
        )
        self.risk_manager.store.update_order(client_id, "SUBMITTED")
        last_attempt_client_id = client_id
        slippage_cap_bps = float(getattr(self.config, "max_slippage_bps", 30) or 30)
        manual_operator_entry = str(decision_key).startswith("dashboard-manual-")
        confirmed_post_only_rejections = 0
        # Reuse existing Demo reads and the existing write. No additional exchange
        # requests, delays, public logs, or changes to the returned exchange order.
        capture = not manual_operator_entry and self._verified_demo_mode()
        samples = []

        def recorded(response):
            return {**response, "demo_quotes_v1": samples} if samples else response

        try:
            book = self.exchange.get_order_book(symbol)
            if not book or not book.get("bids"):
                raise RuntimeError("order book is unavailable for post-only entry")
            anchor_bid = Decimal(str(book["bids"][0][0]))
            if not anchor_bid.is_finite() or anchor_bid <= 0:
                raise RuntimeError("invalid top of book for post-only entry")
            max_price = anchor_bid * (Decimal(1) + Decimal(str(slippage_cap_bps)) / Decimal(10000))
            order = None
            for attempt in range(max(1, max_requotes)):
                started_ms = time.time_ns() // 1_000_000
                book = self.exchange.get_order_book(symbol)
                received_ms = time.time_ns() // 1_000_000
                bids = book.get("bids") if book else None
                if not bids:
                    raise RuntimeError("order book unavailable during post-only chase")
                best_bid = Decimal(str(bids[0][0]))
                if not best_bid.is_finite() or best_bid <= 0:
                    raise RuntimeError("invalid top of book during post-only chase")
                if best_bid > max_price:
                    self.risk_manager.store.update_order(client_id, "CANCELED", response=recorded({"result": "slippage_cap_exceeded"}))
                    self.risk_manager.store.mark_order_applied(client_id)
                    logger.info("Post-only entry aborted for %s: best bid %.8f exceeds slippage cap %.8f", symbol, best_bid, max_price)
                    return None, client_id
                # Binance requires a unique clientOrderId per submitted order; a
                # canceled then re-quoted order must not reuse the parent id or
                # the exchange rejects the duplicate. Keep the stable parent id
                # for the intent journal, but send a distinct id each re-quote.
                attempt_client_id = client_id if attempt == 0 else f"{client_id}{attempt}"
                last_attempt_client_id = attempt_client_id
                if capture:
                    sample = self._quote_sample(book, attempt + 1, started_ms, received_ms)
                    samples.append(sample)
                    sample["submitted_ms"] = time.time_ns() // 1_000_000
                try:
                    order = self.exchange.place_post_only_limit_buy(
                        symbol, format(amount_decimal, "f"), format(best_bid, "f"), attempt_client_id
                    )
                    if capture:
                        sample["returned_ms"] = time.time_ns() // 1_000_000
                except PostOnlyOrderRejected:
                    # Binance confirmed this quote never entered the book.
                    # The bot closes the intent with no fill. The manual desk
                    # can continue its existing bounded re-quote flow.
                    if not manual_operator_entry:
                        if capture:
                            sample["rejected_ms"] = time.time_ns() // 1_000_000
                        self.risk_manager.store.update_order(
                            client_id, "REJECTED",
                            response=recorded({"result": "post_only_rejected_no_fill"}),
                        )
                        self.risk_manager.store.mark_order_applied(client_id)
                        return None, client_id
                    confirmed_post_only_rejections += 1
                    self.risk_manager.store.append_event("manual_post_only_rejected", {
                        "symbol": symbol,
                        "attempt": attempt + 1,
                        "reason": "would_take_liquidity",
                    })
                    logger.info(
                        "Manual post-only quote %s/%s for %s was definitely rejected; re-quoting",
                        attempt + 1, max(1, max_requotes), symbol,
                    )
                    order = None
                    continue
                if not order:
                    self.risk_manager.store.update_order(client_id, "REJECTED", response=recorded({"result": "post_only_rejected_without_order"}))
                    self.risk_manager.store.mark_order_applied(client_id)
                    self.risk_manager.halt(f"Buy order was rejected for {symbol}; operator review required")
                    return None, client_id
                raw_status = str(order.get("status", "")).lower()
                if raw_status in {"closed", "canceled", "cancelled", "rejected", "expired"}:
                    break
                # Still open / partially filled: cancel and confirm the exchange
                # state before sending a replacement. A successful cancel request
                # alone does not prove that the order stopped working.
                order_id = str(order.get("id") or "")
                if not order_id:
                    raise RuntimeError("open post-only order has no exchange order id")
                if capture:
                    sample["cancel_requested_ms"] = time.time_ns() // 1_000_000
                try:
                    self.exchange.cancel_order(order_id, symbol)
                except Exception:
                    # The cancel response can be lost after the exchange acted.
                    # Always read the order state before deciding whether to retry.
                    logger.warning("Cancel response was uncertain for post-only order %s; verifying exchange state", order_id)
                try:
                    confirmed = self.exchange.fetch_order(order_id, symbol)
                except Exception as exc:
                    raise RuntimeError("post-only cancellation outcome could not be verified") from exc
                if not isinstance(confirmed, dict):
                    raise RuntimeError("post-only cancellation returned no order state")
                confirmed_status = str(confirmed.get("status", "")).lower()
                if capture:
                    sample["checked_ms"] = time.time_ns() // 1_000_000
                confirmed_filled = Decimal(str(confirmed.get("filled") or 0))
                if (not confirmed_filled.is_finite() or confirmed_filled < 0
                        or confirmed_filled > amount_decimal):
                    raise RuntimeError("exchange returned an invalid fill amount after cancellation")
                if confirmed_status not in {"closed", "canceled", "cancelled", "rejected", "expired"}:
                    # Do not place another quote while this one might still fill.
                    self.risk_manager.store.update_order(
                        client_id, "UNKNOWN", exchange_order_id=order_id,
                        filled=confirmed_filled,
                        average=confirmed.get("average") or confirmed.get("price"),
                        response={"attempt_client_order_id": attempt_client_id,
                                  "exchange_status": confirmed_status or "unknown",
                                  "cancel_unconfirmed": True},
                    )
                    raise RuntimeError("post-only order remains open or its exchange state is unknown")
                order = confirmed
                raw_status = confirmed_status
                if confirmed_filled > 0:
                    # A partial fill is already real inventory. Stop the chase and
                    # let the normal position/risk path manage only that quantity.
                    break
            if not order:
                self.risk_manager.store.update_order(
                    client_id, "REJECTED",
                    response={"result": "post_only_rejected_no_fill" if confirmed_post_only_rejections else "chase_ended_without_order"},
                )
                self.risk_manager.store.mark_order_applied(client_id)
                return None, client_id
            raw_status = str(order.get("status", "")).lower()
            filled = order.get("filled") or 0
            filled_decimal = Decimal(str(filled))
            if not filled_decimal.is_finite() or filled_decimal < 0 or filled_decimal > amount_decimal:
                raise RuntimeError("exchange returned an invalid fill amount")
            state = {
                "closed": "FILLED", "open": "OPEN", "new": "OPEN",
                "partially_filled": "PARTIALLY_FILLED", "canceled": "CANCELED",
                "cancelled": "CANCELED", "rejected": "REJECTED", "expired": "EXPIRED",
            }.get(raw_status, "UNKNOWN")
            if state in {"CANCELED", "EXPIRED"} and filled_decimal >= amount_decimal * Decimal("0.99999999"):
                # The final quantity may have filled immediately before cancel.
                state = "FILLED"
                order = {**order, "status": "closed"}
            elif state in {"CANCELED", "EXPIRED"} and filled_decimal > 0:
                state = "PARTIAL_CLOSED"
            elif state == "FILLED" and filled_decimal < amount_decimal * Decimal("0.99999999"):
                state = "PARTIAL_CLOSED"
            average = order.get("average") or order.get("price")
            self.risk_manager.store.update_order(
                client_id, state, exchange_order_id=order.get("id"),
                filled=filled, average=average, response=recorded(order),
            )
            if state in {"CANCELED", "REJECTED", "EXPIRED"}:
                # A verified zero-fill maker entry is aborted cleanly.
                self.risk_manager.store.mark_order_applied(client_id)
                logger.info("Post-only entry for %s not filled (state %s); no position opened", symbol, state)
                return None, client_id
            if state in {"PARTIAL_CLOSED", "PARTIALLY_FILLED", "OPEN", "UNKNOWN"}:
                if state != "PARTIAL_CLOSED":
                    raise RuntimeError("post-only order did not reach a confirmed terminal fill state")
                # Leave partial inventory unapplied so reconciliation blocks any
                # further entry until the position ledger records the actual fill.
            return order, client_id
        except Exception as exc:
            existing = self.risk_manager.store.get_order(client_id)
            if existing and existing.get("state") not in {"UNKNOWN", "FILLED", "PARTIAL_CLOSED", "CANCELED", "REJECTED", "EXPIRED"}:
                self.risk_manager.store.update_order(client_id, "UNKNOWN")
            try:
                order = self.exchange.fetch_order_by_client_id(last_attempt_client_id, symbol)
                if not order:
                    raise RuntimeError("order was not returned by reconciliation")
                status = str(order.get("status", "")).lower()
                filled = Decimal(str(order.get("filled") or 0))
                if (status not in {"closed", "canceled", "cancelled", "rejected", "expired"}
                        or not filled.is_finite() or filled < 0 or filled > amount_decimal):
                    raise RuntimeError("reconciled post-only order is not terminal")
                if filled >= amount_decimal * Decimal("0.99999999"):
                    state = "FILLED"
                    order = {**order, "status": "closed"}
                elif filled > 0:
                    state = "PARTIAL_CLOSED"
                    order = {**order, "status": "canceled"}
                else:
                    state = {"rejected": "REJECTED", "expired": "EXPIRED"}.get(status, "CANCELED")
                existing = self.risk_manager.store.get_order(client_id)
                if existing and existing.get("state") in {"UNKNOWN", "SUBMITTED"}:
                    self.risk_manager.store.update_order(
                        client_id, state, exchange_order_id=order.get("id"),
                        filled=filled, average=order.get("average") or order.get("price"),
                        response={**order, "attempt_client_order_id": last_attempt_client_id},
                    )
                if state in {"CANCELED", "REJECTED", "EXPIRED"}:
                    self.risk_manager.store.mark_order_applied(client_id)
                return order, client_id
            except Exception:
                raise RuntimeError("Post-only order outcome remains unknown; operator reconciliation required") from exc

    def _place_and_persist_native_stop(self, symbol: str, entry_order_id: str, fallback_sl: float | None = None, fallback_amount: float | None = None, force: bool = False) -> bool:
        position = self.risk_manager.open_positions.get(symbol)
        if position and getattr(position, "stop_policy", "exchange") == "operator_no_stop" and not force:
            # This is an explicit no-stop position, not a stop restoration.
            # Report False so callers cannot claim an exchange stop was placed.
            return False
        amount = position.amount if position else fallback_amount
        sl_price = position.stop_loss_price if position else fallback_sl
        if not amount or not sl_price or amount <= 0 or sl_price <= 0:
            self.risk_manager.halt(f"Cannot protect missing or invalid position parameters for {symbol}")
            return False
        client_id = self._client_order_id(symbol, "stop", entry_order_id or (position.entry_time if position else int(time.time()*1000)))
        try:
            order = self.exchange.place_native_stop_loss(
                symbol, amount, sl_price, client_id
            )
            if not isinstance(order, dict) or not order.get("id") or str(order.get("status", "")).lower() != "open":
                raise RuntimeError("Exchange did not confirm an open protective stop")
            if position:
                if not self.risk_manager.attach_exchange_stop(symbol, order["id"], client_id):
                    raise RuntimeError("Protective stop reference could not be persisted")
            self.risk_manager.store.append_event("protective_stop_placed", {
                "symbol": symbol, "order_id": str(order["id"]), "client_order_id": client_id,
                "amount": str(amount), "stop_price": str(sl_price),
            })
            return True
        except Exception as exc:
            # A timeout can happen after Binance accepted the stop. Resolve
            # that ambiguous outcome by our stable client ID before treating
            # the position as unprotected or allowing any replacement order.
            try:
                recovered = self.exchange.fetch_order_by_client_id(client_id, symbol)
                if (isinstance(recovered, dict) and recovered.get("id") and
                        str(recovered.get("status", "")).lower() == "open"):
                    if position and not self.risk_manager.attach_exchange_stop(
                            symbol, recovered["id"], client_id):
                        raise RuntimeError("Recovered stop reference could not be persisted")
                    self.risk_manager.store.append_event("protective_stop_recovered_after_ambiguous_response", {
                        "symbol": symbol,
                        "order_id": str(recovered["id"]),
                        "client_order_id": client_id,
                        "amount": str(amount),
                        "stop_price": str(sl_price),
                    })
                    logger.warning("Recovered confirmed protective stop for %s after an ambiguous response", symbol)
                    return True
            except Exception as recovery_exc:
                logger.critical("Initial protective stop state could not be reconciled for %s (%s)", symbol, type(recovery_exc).__name__)
            self.risk_manager.halt(f"Native stop placement/persistence failed for {symbol}; reconcile before continuing")
            logger.critical("Exchange-native stop was not confirmed for %s (%s)", symbol, type(exc).__name__)
            return False

    @staticmethod
    def _exit_protection_status(position, stop_restored: bool) -> str:
        """Describe protection accurately after an uncertain automatic exit."""
        if getattr(position, "stop_policy", "exchange") == "operator_no_stop":
            return "no stop loss is active, as selected"
        return "protective stop restored" if stop_restored else "protective stop could not be restored"

    def _sync_exchange_stop(self, symbol: str) -> bool:
        """Safely synchronize a tightened local break-even or trailing stop to Binance (F-05)."""
        position = self.risk_manager.open_positions.get(symbol)
        if not position or not position.stop_order_id:
            return False
        old_stop_id = position.stop_order_id
        client_id = ""
        try:
            if not self.exchange.cancel_order(old_stop_id, symbol):
                self.risk_manager.halt(f"Exchange stop replacement state is uncertain for {symbol}; reconcile before continuing")
                logger.critical("Could not confirm cancellation of old stop %s for %s", old_stop_id, symbol)
                return False
            cleared_persistently = self.risk_manager.clear_exchange_stop(symbol)
            if not cleared_persistently:
                # Keep going to restore exchange protection even if the durable
                # state write failed; attach_exchange_stop will retry persistence.
                self.risk_manager.halt(f"Canceled exchange stop reference could not be persisted for {symbol}")
            client_id = self._client_order_id(symbol, "stop_trail", f"{int(time.time()*1000)}")
            new_stop = self.exchange.place_native_stop_loss(
                symbol, position.amount, position.stop_loss_price, client_id
            )
            if isinstance(new_stop, dict) and new_stop.get("id") and str(new_stop.get("status", "")).lower() == "open":
                if not self.risk_manager.attach_exchange_stop(symbol, new_stop["id"], client_id):
                    raise RuntimeError("Replacement stop reference could not be persisted")
                self.risk_manager.store.append_event("exchange_stop_tightened", {
                    "symbol": symbol, "old_order_id": old_stop_id, "new_order_id": str(new_stop["id"]),
                    "new_stop_price": position.stop_loss_price
                })
                logger.info("Synchronized tightened stop to Binance for %s at $%s", symbol, position.stop_loss_price)
                return True
            else:
                raise RuntimeError("Replacement exchange stop not confirmed open")
        except Exception as exc:
            if client_id:
                try:
                    recovered = self.exchange.fetch_order_by_client_id(client_id, symbol)
                    if (isinstance(recovered, dict) and recovered.get("id") and
                            str(recovered.get("status", "")).lower() == "open" and
                            self.risk_manager.attach_exchange_stop(symbol, recovered["id"], client_id)):
                        self.risk_manager.store.append_event("exchange_stop_recovered_after_sync_error", {
                            "symbol": symbol,
                            "old_order_id": old_stop_id,
                            "new_order_id": str(recovered["id"]),
                        })
                        logger.warning("Recovered confirmed replacement stop for %s after an ambiguous sync response", symbol)
                        return True
                except Exception as recovery_exc:
                    logger.critical("Replacement stop state could not be reconciled for %s (%s)", symbol, type(recovery_exc).__name__)
            self.risk_manager.halt(f"Replacement exchange stop failed for {symbol}; protective order must be reconciled immediately")
            logger.critical("Failed to synchronize exchange stop for %s (%s)", symbol, type(exc).__name__)
            return False

    def _recover_terminal_partial_sell(
        self, symbol: str, order: dict, client_order_id: str, requested_amount,
        *, position_already_reduced: bool = False,
    ) -> bool:
        """Reconcile terminal exits and distinguish exchange precision from a genuine partial fill."""
        if not isinstance(order, dict) or str(order.get("status", "")).lower() not in {"closed", "canceled", "rejected", "expired"}:
            return False
        try:
            filled = Decimal(str(order.get("filled") or 0))
            requested = Decimal(str(requested_amount))
            if (not filled.is_finite() or not requested.is_finite()
                    or filled <= 0 or requested <= 0
                    or filled >= requested * Decimal("0.99999999")):
                return False
            position = self.risk_manager.open_positions.get(symbol)
            if not position:
                raise ValueError("tracked position is missing")
            expected_remaining = None
            fees = self._order_fee_entries(order)
            if fees is not None:
                base = symbol.split("/")[0]
                base_fee = sum((Decimal(str(fee["cost"])) for fee in fees
                                if str(fee.get("currency")) == base), Decimal("0"))
                if not base_fee.is_finite() or base_fee < 0:
                    raise ValueError("sell base-asset fee is invalid")
                expected_remaining = requested - filled - base_fee
                if not expected_remaining.is_finite() or expected_remaining < 0:
                    raise ValueError("sell fees exceed the expected remaining quantity")
            elif self._verified_demo_mode():
                net, commissions_verified = self._resolve_net_base_filled(order, symbol)
                if commissions_verified and net is not None:
                    expected_remaining = requested - filled - (filled - net)
                    if not expected_remaining.is_finite() or expected_remaining < 0:
                        raise ValueError("sell fees exceed the expected remaining quantity")

            balance, open_orders = self.exchange.fetch_account_snapshot()
            base = symbol.split("/")[0]
            baseline = self.risk_manager.store.read_state("baseline_asset_balances") or {}
            if base not in baseline:
                raise ValueError("base-asset balance baseline is unavailable")
            if any(
                isinstance(item, dict)
                and str(item.get("symbol", "")).split("/")[0] == base
                for item in open_orders
            ):
                raise ValueError("an exchange order for this base asset remains open")
            other_positions = sum((
                Decimal(str(position.amount))
                for other_symbol, position in self.risk_manager.open_positions.items()
                if other_symbol != symbol and other_symbol.split("/")[0] == base
            ), Decimal("0"))
            total_base = Decimal(str((balance.get("total") or {}).get(base) or 0))
            baseline_base = Decimal(str(baseline[base]))
            remaining = total_base - baseline_base - other_positions
            if not remaining.is_finite() or remaining < 0 or remaining > requested:
                raise ValueError("partial sell balance is outside expected position bounds")
            quantity_tolerance = Decimal("0.00000002")
            current_amount = Decimal(str(position.amount))
            if position_already_reduced:
                if (current_amount <= 0
                        or (expected_remaining is not None
                            and abs(current_amount - expected_remaining) > quantity_tolerance)
                        or abs(remaining - current_amount) > quantity_tolerance):
                    raise ValueError("persisted partial remainder does not match the exchange wallet")
            elif expected_remaining is not None and abs(remaining - expected_remaining) > quantity_tolerance:
                raise ValueError("exchange remainder does not match confirmed sell fills and fees")
            dust = remaining > 0 and self._below_minimum_notional(symbol, remaining)
            rounded_full_sell = False
            if (self._verified_demo_mode() and not position_already_reduced and position.accounting_complete
                    and order.get("status") == "closed" and expected_remaining is not None
                    and (remaining == 0 or dust)):
                try:
                    precise = Decimal(str(self.exchange.amount_to_precision(symbol, requested)))
                    rounded_full_sell = (precise.is_finite() and precise == filled
                                         and Decimal(str(order.get("amount"))) == filled)
                except (InvalidOperation, TypeError, ValueError):
                    pass
            record = None
            if remaining == 0:
                fill_price = float(order.get("average") or order.get("price") or 0)
                if not math.isfinite(fill_price) or fill_price <= 0:
                    raise ValueError("partial sell response has no valid average fill price")
                fee_cost = self._resolve_fee_quote_cost(order, symbol, fill_price)
                if fee_cost is None and not self.risk_manager.mark_position_accounting_incomplete(symbol):
                    raise ValueError("incomplete accounting status could not be persisted")
                record = self.risk_manager.close_position(
                    symbol, fill_price, "Sell reconciled; no position balance remains",
                    fee_cost=fee_cost, closed_amount=float(filled),
                )
                if not record:
                    raise ValueError("closed position could not be persisted")
                self._log_closed_trade(record, record.reason, fill_price, str(order.get("id", "")))
            elif dust:
                # A prior interrupted recovery may already have reduced the
                # persisted position to the residual. Restore the pre-sell
                # quantity only long enough to allocate the confirmed fill;
                # accounting stays incomplete because the residual is dust.
                if position_already_reduced:
                    if not self.risk_manager.update_position_amount(symbol, float(requested)):
                        raise ValueError("original sell quantity could not be restored for accounting")
                fill_price = float(order.get("average") or order.get("price") or 0)
                if not math.isfinite(fill_price) or fill_price <= 0:
                    raise ValueError("dust remainder response has no valid average fill price")
                fee_cost = self._resolve_fee_quote_cost(order, symbol, fill_price)
                if (not rounded_full_sell or fee_cost is None) and not self.risk_manager.mark_position_accounting_incomplete(symbol):
                    raise ValueError("incomplete accounting status could not be persisted")
                record = self.risk_manager.close_position(
                    symbol, fill_price,
                    "Sell reconciled; remaining balance is below Binance's minimum order size",
                    fee_cost=fee_cost, closed_amount=float(filled),
                )
                if not record:
                    raise ValueError("dust-close trade could not be persisted")
                # Keep other positions of the same base asset in the expected
                # balance while moving only this unsellable remainder to baseline.
                updated_baseline = dict(baseline)
                updated_baseline[base] = str(total_base - other_positions)
                self.risk_manager.store.write_state("baseline_asset_balances", updated_baseline)
                self._log_closed_trade(record, record.reason, fill_price, str(order.get("id", "")))
                self.risk_manager.store.append_event("sell_dust_reconciled", {
                    "symbol": symbol, "order_id": str(order.get("id", "")),
                    "buy_order_id": str(getattr(position, "order_id", "") or ""),
                    "filled": str(filled), "remaining_dust": str(remaining),
                    "baseline_balance": updated_baseline[base],
                    "accounting_complete": bool(record.accounting_complete),
                    "quantity_rounding_only": rounded_full_sell,
                })
            else:
                if (not position_already_reduced
                        and not self.risk_manager.update_position_amount(symbol, float(remaining))):
                    raise ValueError("remaining position quantity could not be persisted")
                if (getattr(position, "stop_policy", "exchange") != "operator_no_stop"
                        and not self._place_and_persist_native_stop(symbol, str(order.get("id", "")))):
                    raise ValueError("remaining position could not be protected by a new exchange stop")
            self.risk_manager.store.mark_order_applied(client_order_id)
            self.risk_manager.store.append_event("partial_exit_reconciled", {
                "symbol": symbol, "order_id": str(order.get("id", "")),
                "buy_order_id": str(getattr(position, "order_id", "") or ""),
                "filled": str(filled), "remaining": str(remaining),
                "accounting_complete": bool(record.accounting_complete) if record else False,
            })
            if rounded_full_sell and record and record.accounting_complete:
                # Only a complete, precision-rounded fill with verified fees
                # can skip manual review. Any other balance/order mismatch
                # will still halt this worker during the fresh account check.
                self._reconcile_exchange_state()
                return True
            self.risk_manager.set_exit_only()
            self.risk_manager.halt(f"Partial sell for {symbol} was reconciled; manual review required")
            return True
        except Exception as exc:
            self.risk_manager.halt(f"Partial sell for {symbol} could not be safely reconciled; operator action required")
            logger.critical("Partial sell recovery failed for %s (%s)", symbol, type(exc).__name__)
            return False

    def reconcile_terminal_demo_sell(self, symbol: str) -> dict:
        """Apply a saved, terminal Binance Demo sell without submitting an order."""
        if not (self.config.exchange.paper_trading and self.config.exchange.paper_environment == "demo"):
            return {"success": False, "message": "This recovery is available only for Binance Demo."}
        if getattr(self.exchange, "is_fallback_simulated", False):
            return {"success": False, "message": "Authenticated Binance Demo data is unavailable; no records were changed."}
        if not self.risk_manager._is_halted:
            return {"success": False, "message": "This recovery is available only while a safety halt is active."}
        if symbol not in {pair.strip() for pair in self.config.strategy.trading_pairs}:
            return {"success": False, "message": "Choose a configured Binance Demo market."}
        if not self._cycle_lock.acquire(timeout=10):
            return {"success": False, "message": "The bot is checking the account. Wait briefly and try again."}
        try:
            position = self.risk_manager.open_positions.get(symbol)
            if not position or position.stop_order_id:
                return {"success": False, "message": "Recovery requires one tracked position with no saved exchange stop."}
            unresolved = self.risk_manager.store.unresolved_orders()
            candidates = [intent for intent in unresolved
                          if intent.get("symbol") == symbol
                          and str(intent.get("side", "")).lower() == "sell"
                          and intent.get("state") in {"FILLED", "PARTIAL_CLOSED", "CANCELED", "REJECTED", "EXPIRED"}
                          and intent.get("exchange_order_id")]
            if (len(candidates) != 1 or len(unresolved) != 1):
                return {"success": False, "message": "The bot does not have exactly one saved completed sell to reconcile. No records were changed."}
            intent = candidates[0]
            order_id = str(intent.get("exchange_order_id"))
            order = self.exchange.fetch_order(order_id, symbol)
            if (not isinstance(order, dict) or str(order.get("id")) != order_id
                    or str(order.get("symbol")) != symbol
                    or str(order.get("side", "")).lower() != "sell"
                    or str(order.get("status", "")).lower() not in {"closed", "canceled", "rejected", "expired"}):
                return {"success": False, "message": "Binance does not confirm this saved sell as terminal. No records were changed."}
            order_info = order.get("info")
            exchange_client_id = str(order.get("clientOrderId") or (
                order_info.get("clientOrderId") if isinstance(order_info, dict) else ""
            ) or "")
            if exchange_client_id and exchange_client_id != str(intent.get("client_order_id")):
                return {"success": False, "message": "The Binance sell belongs to a different order request. No records were changed."}
            try:
                requested_amount = Decimal(str(intent.get("amount")))
                request_json = intent.get("request_json") or {}
                if isinstance(request_json, str):
                    request_json = json.loads(request_json)
                if (not requested_amount.is_finite() or requested_amount <= 0
                        or not isinstance(request_json, dict)
                        or Decimal(str(request_json.get("amount"))) != requested_amount
                        or str(request_json.get("side", "sell")).lower() != "sell"
                        or str(request_json.get("symbol", symbol)) != symbol):
                    raise ValueError("saved request does not match the terminal sell intent")
                # The intent stores the requested quantity before Binance's
                # LOT_SIZE precision rounding. A valid market sell can thus
                # have a slightly smaller exchange quantity (for example,
                # 0.00841158 requested -> 0.00841 submitted). Verify the
                # exchange quantity against Binance/CCXT's exact precision
                # result, and verify raw origQty where available; do not
                # compare it directly with the unrounded intent amount.
                exchange_amount = Decimal(str(order.get("amount")))
                precision_amount = Decimal(str(
                    self.exchange.amount_to_precision(symbol, requested_amount)
                ))
                if (not exchange_amount.is_finite() or exchange_amount <= 0
                        or not precision_amount.is_finite() or precision_amount <= 0
                        or exchange_amount != precision_amount):
                    raise ValueError("Binance order quantity does not match the precision-adjusted sell request")
                filled_amount = Decimal(str(order.get("filled") or 0))
                if (not filled_amount.is_finite() or filled_amount < 0
                        or filled_amount > exchange_amount):
                    raise ValueError("Binance filled quantity is outside the submitted order quantity")
                raw_order = order.get("info") or {}
                raw_quantity = raw_order.get("origQty") if isinstance(raw_order, dict) else None
                if raw_quantity not in (None, ""):
                    raw_amount = Decimal(str(raw_quantity))
                    if not raw_amount.is_finite() or raw_amount != exchange_amount:
                        raise ValueError("Binance raw order quantity does not match the returned order")
                current_amount = Decimal(str(position.amount))
                position_already_reduced = current_amount < requested_amount
            except (InvalidOperation, TypeError, ValueError, json.JSONDecodeError):
                return {"success": False, "message": "The saved sell quantity could not be verified against Binance. Trading stays halted."}
            if not self._recover_terminal_partial_sell(
                    symbol, order, str(intent.get("client_order_id")), requested_amount,
                    position_already_reduced=position_already_reduced):
                return {"success": False, "message": "The Binance sell could not be safely matched to the remaining wallet balance. Trading stays halted."}
            reconciled = self._reconcile_exchange_state()
            self.risk_manager.set_exit_only()
            if reconciled:
                self.risk_manager.halt("Demo sell reconciled; operator review required before resuming")
            if not reconciled:
                return {"success": False, "message": "The sell was recorded, but the full Binance account check still needs review. Trading stays halted."}
            return {
                "success": True,
                "message": "Binance confirms the sell and the remaining balance is reconciled. The safety halt remains until you review the result and resume.",
                "trading_halted": True,
            }
        except Exception as exc:
            self.risk_manager.halt(f"Demo sell reconciliation failed for {symbol}; operator review required")
            logger.error("Demo sell reconciliation failed for %s (%s)", symbol, type(exc).__name__)
            return {"success": False, "message": "The Binance sell could not be verified safely. Trading remains halted; check the account status and logs."}
        finally:
            self._cycle_lock.release()

    def _pending_unbaselined_stop_review(self) -> dict | None:
        """Return a protective-stop event whose missing asset baseline is unreviewed."""
        try:
            events = self.risk_manager.store.list_events(200)
        except Exception:
            return None
        latest_ack_id = max(
            (int(event.get("id", 0)) for event in events
             if event.get("event_type") == "protective_stop_review_acknowledged"),
            default=0,
        )
        for event in events:
            if (event.get("event_type") == "protective_stop_filled"
                    and int(event.get("id", 0)) > latest_ack_id
                    and isinstance(event.get("details"), dict)
                    and event["details"].get("baseline_was_missing") is True):
                return event
        return None

    def _below_minimum_notional(self, symbol: str, amount: Decimal) -> bool:
        """Whether ``amount`` of ``symbol`` is below the exchange minimum notional.

        A partial fill can leave a remnant too small to sell. Treat that remnant
        as dust so reconciliation can record it into the balance baseline instead
        of failing forever. Returns False on any uncertainty (fail closed).
        """
        try:
            limits = self.exchange.get_market_limits(symbol)
            min_cost = limits.get("min_cost")
            if min_cost is None:
                return False
            price = self.exchange.get_current_price(symbol)
            if price is None or price <= 0 or not math.isfinite(float(price)):
                return False
            notional = amount * Decimal(str(price))
            return notional.is_finite() and notional < Decimal(str(min_cost))
        except Exception:
            return False

    @staticmethod
    def _parse_utc_timestamp(value):
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
        except (TypeError, ValueError, OverflowError):
            return None

    def _asset_baseline_cutoff(self, asset: str):
        """Find the last durable event that set this asset's opening-balance baseline."""
        marker_types = {
            "external_close_reconciled", "sell_dust_reconciled", "protective_stop_filled",
            "protective_stop_balance_rebased_after_review", "dust_balance_rebased",
            "verified_asset_fee_reconciled", "demo_asset_balance_rebased_after_review",
            "demo_account_reset_balance_baselined", "paper_environment_changed",
            "paper_environment_baselined",
        }
        try:
            try:
                events = self.risk_manager.store.list_events(2000, event_types=marker_types)
            except TypeError:
                # Compatibility for small third-party/test stores. Production
                # stores filter in SQL so high-volume market checks cannot hide
                # an older, durable balance-baseline marker.
                events = self.risk_manager.store.list_events(2000)
        except Exception:
            return None
        cutoffs = []
        for event in events:
            if not isinstance(event, dict):
                continue
            details = event.get("details")
            # SQLite stores event details as JSON text while PostgreSQL's
            # JSONB adapter normally returns a mapping. Older PostgreSQL
            # deployments and migration paths may still return serialized
            # JSON, so normalize both representations before trusting an
            # audit record as a balance-baseline marker.
            if isinstance(details, str):
                try:
                    details = json.loads(details)
                except (TypeError, ValueError):
                    continue
            if not isinstance(details, dict):
                continue
            kind = event.get("event_type")
            relevant = False
            if kind in {
                "external_close_reconciled", "sell_dust_reconciled", "protective_stop_filled",
                "protective_stop_balance_rebased_after_review", "dust_balance_rebased",
                "verified_asset_fee_reconciled", "demo_asset_balance_rebased_after_review",
            }:
                symbol = str(details.get("symbol") or "")
                relevant = symbol.split("/", 1)[0] == asset
                relevant = relevant or (
                    kind in {"verified_asset_fee_reconciled", "demo_asset_balance_rebased_after_review"}
                    and details.get("asset") == asset
                )
            elif kind == "demo_account_reset_balance_baselined":
                new_baseline = details.get("new_baseline")
                relevant = isinstance(new_baseline, dict) and asset in new_baseline
            elif kind == "paper_environment_changed":
                relevant = True
            elif kind == "paper_environment_baselined":
                relevant = details.get("existing_baseline") is False
            if relevant:
                timestamp = self._parse_utc_timestamp(event.get("created_at"))
                if timestamp is not None:
                    cutoffs.append(timestamp)
        return max(cutoffs) if cutoffs else None

    def _verified_fee_asset_deduction_since_baseline(self, asset: str, *, require_applied_orders: bool = False):
        """Sum third-asset commissions from complete Binance history after the baseline."""
        cutoff = self._asset_baseline_cutoff(asset)
        fetch_my_trades = getattr(self.exchange, "fetch_my_trades_since", None)
        if cutoff is None:
            logger.warning(
                "Verified %s fee reconciliation skipped: no timestamped audit event proves when its saved balance baseline began",
                asset,
            )
            return None
        if not callable(fetch_my_trades):
            logger.warning("Verified %s fee reconciliation skipped: private Binance trade-history reader is unavailable", asset)
            return None
        deduction = Decimal("0")
        order_ids = []
        seen_trade_ids = set()
        base_fill_totals = {}
        base_fill_fees = {}
        order_fill_totals = {}
        fee_orders = set()
        since_ms = int(cutoff.timestamp() * 1000)
        symbols = sorted(set(getattr(self.config.strategy, "trading_pairs", []) or []))
        if not symbols:
            logger.warning("Verified %s fee reconciliation skipped: no configured pairs to check", asset)
            return None
        for symbol in symbols:
            if not isinstance(symbol, str) or "/" not in symbol:
                return None
            base = symbol.split("/", 1)[0]
            try:
                fills = fetch_my_trades(symbol, since_ms, 1000)
            except Exception as exc:
                logger.warning("Verified %s fee reconciliation skipped: Binance fill history failed for %s (%s)",
                               asset, symbol, type(exc).__name__)
                return None
            if not isinstance(fills, list):
                logger.warning("Verified %s fee reconciliation skipped: Binance fill history is incomplete for %s",
                               asset, symbol)
                return None
            for fill in fills:
                if not isinstance(fill, dict) or str(fill.get("symbol") or symbol) != symbol:
                    return None
                created = self._parse_utc_timestamp(fill.get("datetime"))
                if created is None and fill.get("timestamp") is not None:
                    try:
                        created = datetime.fromtimestamp(float(fill["timestamp"]) / 1000, tz=timezone.utc)
                    except (TypeError, ValueError, OverflowError, OSError):
                        return None
                if created is None:
                    return None
                if created <= cutoff:
                    continue
                order_id = str(fill.get("order") or fill.get("orderId") or "")
                trade_id = str(fill.get("id") or fill.get("tradeId") or "")
                if not order_id or not trade_id or (symbol, trade_id) in seen_trade_ids:
                    logger.warning("Verified %s fee reconciliation skipped: ambiguous fill identity for %s", asset, symbol)
                    return None
                seen_trade_ids.add((symbol, trade_id))
                try:
                    amount = Decimal(str(fill.get("amount")))
                    fees = self._order_fee_entries(fill)
                    if not amount.is_finite() or amount <= 0 or not fees:
                        return None
                    key = (symbol, order_id)
                    order_fill_totals[key] = order_fill_totals.get(key, Decimal("0")) + amount
                    base_fee = Decimal("0")
                    for fee in fees:
                        cost = Decimal(str(fee.get("cost")))
                        currency = str(fee.get("currency") or "")
                        if not currency or not cost.is_finite() or cost < 0:
                            return None
                        if currency == asset and base == asset:
                            base_fee += cost
                    if base == asset:
                        # A BNB/USDT entry changes the asset balance by the
                        # fill quantity as well as any commission. It is safe
                        # to exclude that trade's base fee from the external
                        # fee deduction only if this exact order is the still
                        # open tracked position and its net fills match it.
                        position = self.risk_manager.open_positions.get(symbol)
                        position_order_id = str(getattr(position, "order_id", "") or "") if position else ""
                        fill_side = str(fill.get("side") or "").lower()
                        if (not position or position_order_id != order_id
                                or (fill_side and fill_side != "buy")):
                            logger.warning("Verified %s fee reconciliation skipped: untracked %s fill %s changes the asset balance",
                                           asset, symbol, order_id)
                            return None
                        key = (symbol, order_id)
                        base_fill_totals[key] = base_fill_totals.get(key, Decimal("0")) + amount
                        base_fill_fees[key] = base_fill_fees.get(key, Decimal("0")) + base_fee
                    for fee in fees:
                        cost = Decimal(str(fee.get("cost")))
                        currency = str(fee.get("currency") or "")
                        if not currency or not cost.is_finite() or cost < 0:
                            return None
                        if currency == asset and base != asset:
                            deduction += cost
                    if base != asset and any(str(fee.get("currency") or "") == asset for fee in fees):
                        order_ids.append(order_id)
                        fee_orders.add((symbol, order_id))
                except (InvalidOperation, TypeError, ValueError, AttributeError, ArithmeticError):
                    return None
        for (symbol, order_id), gross_amount in base_fill_totals.items():
            position = self.risk_manager.open_positions.get(symbol)
            if not position:
                return None
            try:
                net_fill = gross_amount - base_fill_fees[(symbol, order_id)]
                tracked_amount = Decimal(str(position.amount))
                tolerance = Decimal("0.00000001")
                if (not net_fill.is_finite() or not tracked_amount.is_finite()
                        or net_fill <= 0 or abs(net_fill - tracked_amount) > tolerance):
                    logger.warning("Verified %s fee reconciliation skipped: tracked %s quantity does not match its complete Binance fills",
                                   asset, symbol)
                    return None
            except (InvalidOperation, TypeError, ValueError, ArithmeticError):
                return None
        if require_applied_orders and fee_orders:
            # Routine recovery requires the complete private fills of each fee
            # order to agree with an applied order or a verified closed trade.
            # Match market and order ID together because exchange IDs are not
            # assumed to be unique across markets.
            try:
                known = {}
                for row in self.risk_manager.store.list_order_intents(10000):
                    if row.get("applied") and row.get("state") in {"FILLED", "PARTIAL_CLOSED"}:
                        key = (str(row.get("symbol")), str(row.get("exchange_order_id")))
                        if key in fee_orders:
                            known.setdefault(key, set()).add(Decimal(str(row.get("filled"))))
                for row in self.risk_manager.store.list_trades(10000):
                    if row.get("action") == "SELL" and row.get("accounting_complete") is True:
                        key = (str(row.get("symbol")), str(row.get("order_id")))
                        if key in fee_orders:
                            known.setdefault(key, set()).add(Decimal(str(row.get("amount"))))
                if any(known.get(key) != {order_fill_totals[key]} for key in fee_orders):
                    return None
            except (InvalidOperation, TypeError, ValueError, AttributeError, ArithmeticError):
                return None
        return (deduction, sorted(set(order_ids))) if deduction > 0 else None

    def _reconcile_verified_fee_asset_mismatch(
        self, asset, reported, expected, baseline, local, tolerances, open_orders,
    ) -> tuple[bool, Decimal | None, bool]:
        """Apply an exactly fill-proven third-asset fee debit without hiding other balance drift."""
        if self.risk_manager.store.unresolved_orders():
            return False, None, False
        # Full account reconciliation has already matched every open order
        # against a tracked protective stop. A Demo stop for another asset
        # does not prevent correcting an exactly proven fee debit.
        if open_orders and (
                not self.config.exchange.paper_trading or self.config.exchange.paper_environment != "demo"
                or any(str(order.get("symbol") or "").split("/", 1)[0] == asset for order in open_orders)):
            return False, None, False
        routine_proof = (self._verified_fee_asset_deduction_since_baseline(asset, require_applied_orders=True)
                         if self._verified_demo_mode()
                         and all(self._protective_stop_trigger(order) is not None for order in open_orders) else None)
        verified = routine_proof or self._verified_fee_asset_deduction_since_baseline(asset)
        if not verified:
            return False, None, False
        fee_amount, order_ids = verified
        shortfall = expected - reported
        if (not shortfall.is_finite() or shortfall <= 0
                or abs(shortfall - fee_amount) > (min(tolerances[asset], Decimal("0.00000001"))
                                                  if open_orders else tolerances[asset])):
            return False, fee_amount, False
        routine = routine_proof is not None and abs(shortfall - fee_amount) <= Decimal("0.00000001")
        position_symbol = None
        try:
            baseline_before = Decimal(str(baseline.get(asset, "0")))
            if not baseline_before.is_finite() or baseline_before < 0:
                return False, fee_amount, False
            from_baseline = min(baseline_before, fee_amount)
            from_position = fee_amount - from_baseline
            position_candidates = [
                (symbol, position) for symbol, position in self.risk_manager.open_positions.items()
                if symbol.split("/", 1)[0] == asset
            ]
            updated_position = None
            expected_position_amount = None
            if from_position > tolerances[asset] or (routine and from_position > 0):
                if len(position_candidates) != 1:
                    return False, fee_amount, False
                position_symbol, position = position_candidates[0]
                if (getattr(position, "route", "") != "manual_operator"
                        or getattr(position, "stop_order_id", "")
                        or getattr(position, "stop_client_order_id", "")):
                    return False, fee_amount, False
                original_amount = position.amount
                original_accounting_complete = position.accounting_complete
                original_entry_fee = position.entry_fee_quote
                amount_before = Decimal(str(position.amount))
                amount_after_raw = amount_before - from_position
                if not amount_before.is_finite() or amount_after_raw <= 0:
                    return False, fee_amount, False
                # The saved position is an inventory ledger, not an order
                # request. Binance's LOT_SIZE precision may be coarser than
                # fee-denominated wallet balances (e.g. BNB commissions leave
                # 8 decimal places while the sell order step is 0.001). Keep
                # the exact verified wallet quantity here; order placement
                # rounds separately and any unsellable remainder is handled
                # by the existing dust reconciliation path.
                amount_after = amount_after_raw
                if not amount_after.is_finite() or amount_after <= 0:
                    return False, fee_amount, False
                routine = (routine and original_accounting_complete and position.stop_policy == "operator_no_stop"
                           and math.isfinite(original_entry_fee) and original_entry_fee >= 0)
                position.amount = float(amount_after)
                if routine:
                    # Remaining inventory retains its original per-unit entry
                    # cost and fee basis. The other order already bears the
                    # commission paid from these units.
                    position.entry_fee_quote = original_entry_fee * float(amount_after / amount_before)
                else:
                    position.accounting_complete = False
                updated_position = position.to_dict()
                expected_position_amount = str(original_amount)
            new_baseline = baseline_before - from_baseline
            details = {
                "asset": asset,
                "previous_baseline": str(baseline_before),
                "new_baseline": str(new_baseline),
                "reported_balance": str(reported),
                "expected_balance_before": str(expected),
                "verified_fee_amount": str(fee_amount),
                "baseline_fee_amount": str(from_baseline),
                "position_fee_amount": str(from_position),
                "position_symbol": position_symbol,
                "order_ids": order_ids[:20],
                "evidence": "complete Binance private fills matched saved terminal orders",
                "routine_verified_fee": routine,
            }
            recorder = getattr(self.risk_manager.store, "reconcile_verified_asset_fee", None)
            if not callable(recorder):
                if position_symbol:
                    position.amount = original_amount
                    position.accounting_complete = original_accounting_complete
                    position.entry_fee_quote = original_entry_fee
                return False, fee_amount, False
            applied = recorder(
                asset=asset, expected_baseline=str(baseline.get(asset, "0")), new_baseline=str(new_baseline),
                position_symbol=position_symbol, expected_position_amount=expected_position_amount,
                updated_position=updated_position, details=details,
            )
            if not applied:
                if position_symbol:
                    position.amount = original_amount
                    position.accounting_complete = original_accounting_complete
                    position.entry_fee_quote = original_entry_fee
                return False, fee_amount, False
            baseline[asset] = str(new_baseline)
            if routine:
                logger.info("Reconciled exact %s commissions against applied orders and preserved accounting", asset)
                return True, fee_amount, True
            if position_symbol:
                logger.warning(
                    "Verified %s commission reduced manually managed %s quantity; accounting review required",
                    asset, position_symbol,
                )
            logger.warning(
                "Reconciled %s wallet reduction against verified Binance third-asset fees; entries remain paused for review",
                asset,
            )
            return True, fee_amount, False
        except (InvalidOperation, TypeError, ValueError, ArithmeticError):
            if position_symbol and "original_amount" in locals():
                position.amount = original_amount
                position.accounting_complete = original_accounting_complete
                position.entry_fee_quote = original_entry_fee
            return False, fee_amount, False

    def _reconcile_terminal_no_fill_order_intents(self) -> None:
        """Resolve journaled orders only when Binance confirms every attempt ended unfilled."""
        def unresolved(detail: str) -> ValueError:
            # Include a short, non-sensitive reason in the audit event so a
            # blocked reconciliation can be diagnosed without exposing raw
            # exchange responses, credentials, or full client order IDs.
            return ValueError(f"unresolved local order intent exists ({detail})")

        for intent in self.risk_manager.store.unresolved_orders():
            if not isinstance(intent, dict):
                raise unresolved("invalid_intent")
            if intent.get("state") not in {"PENDING", "SUBMITTED", "UNKNOWN", "OPEN", "PARTIALLY_FILLED"}:
                # A terminal but unapplied fill may represent real inventory or
                # proceeds; it must be repaired by the position/trade ledger.
                raise unresolved("terminal_order_not_applied")
            symbol = str(intent.get("symbol") or "")
            client_id = str(intent.get("client_order_id") or "")
            if not symbol or not client_id:
                raise unresolved("missing_symbol_or_client_id")
            # SQLite returns the legacy JSON column as text, while Postgres
            # JSONB drivers return it as a decoded mapping. Accept both storage
            # representations so migrated maker intents can be reconciled.
            raw_request = intent.get("request_json")
            if isinstance(raw_request, dict):
                request = raw_request
            elif isinstance(raw_request, str):
                try:
                    request = json.loads(raw_request or "{}")
                except json.JSONDecodeError as exc:
                    raise unresolved("invalid_request_record") from exc
            else:
                raise unresolved("invalid_request_record")
            if not isinstance(request, dict):
                raise unresolved("invalid_request_record")

            # The maker chase used the stable parent id plus suffixes 1-4. Check
            # every possible order so an old still-working requote can never be
            # hidden by a canceled final attempt.
            candidate_ids = [client_id]
            if str(intent.get("side", "")).upper() == "BUY" and request.get("post_only") is True:
                candidate_ids.extend(f"{client_id}{attempt}" for attempt in range(1, 5))
            found_orders = []
            seen_exchange_ids = set()
            for candidate_id in candidate_ids:
                try:
                    order = self.exchange.fetch_order_by_client_id(candidate_id, symbol)
                except Exception as exc:
                    raise unresolved(f"order_lookup_failed:{type(exc).__name__}") from exc
                if not order:
                    continue
                if not isinstance(order, dict):
                    raise unresolved("invalid_exchange_order_response")
                exchange_id = str(order.get("id") or "")
                if exchange_id and exchange_id in seen_exchange_ids:
                    continue
                if exchange_id:
                    seen_exchange_ids.add(exchange_id)
                status = str(order.get("status", "")).lower()
                try:
                    if order.get("filled") is None:
                        raise unresolved("exchange_fill_quantity_missing")
                    filled = Decimal(str(order["filled"]))
                except (InvalidOperation, TypeError, ValueError) as exc:
                    if isinstance(exc, ValueError) and str(exc).startswith("unresolved local order intent exists"):
                        raise
                    raise unresolved("invalid_exchange_fill_quantity") from exc
                if (status not in {"canceled", "cancelled", "rejected", "expired"}
                        or not filled.is_finite() or filled != 0):
                    raise unresolved(f"attempt_not_confirmed_zero_fill:{status or 'unknown'}")
                found_orders.append(order)

            if not found_orders and intent.get("exchange_order_id"):
                # Fallback for exchanges that cannot resolve by client id while
                # retaining a persisted exchange order id.
                try:
                    order = self.exchange.fetch_order(str(intent["exchange_order_id"]), symbol)
                    status = str(order.get("status", "")).lower() if isinstance(order, dict) else ""
                    if not isinstance(order, dict) or order.get("filled") is None:
                        raise unresolved("exchange_fill_quantity_missing")
                    filled = Decimal(str(order["filled"]))
                except Exception as exc:
                    if isinstance(exc, ValueError) and str(exc).startswith("unresolved local order intent exists"):
                        raise
                    raise unresolved(f"exchange_id_lookup_failed:{type(exc).__name__}") from exc
                if (status not in {"canceled", "cancelled", "rejected", "expired"}
                        or not filled.is_finite() or filled != 0):
                    raise unresolved(f"exchange_id_not_confirmed_zero_fill:{status or 'unknown'}")
                found_orders.append(order)

            # No matching client order is also safe only because the private
            # exchange lookup returned a confirmed not-found result for every
            # id. Account balances and open orders are checked separately in
            # this same reconciliation pass before it is allowed to complete.
            final_state = "CANCELED" if intent.get("state") != "PENDING" else "REJECTED"
            response = {
                "result": "exchange_confirmed_no_fill",
                "orders_checked": len(candidate_ids),
                "orders_found": len(found_orders),
            }
            self.risk_manager.store.update_order(
                client_id, final_state,
                exchange_order_id=(found_orders[-1].get("id") if found_orders else intent.get("exchange_order_id")),
                filled="0", response=response,
            )
            self.risk_manager.store.mark_order_applied(client_id)
            self.risk_manager.store.append_event("order_reconciled_no_fill", {
                "symbol": symbol,
                "side": str(intent.get("side", "")).lower(),
                "orders_checked": len(candidate_ids),
                "orders_found": len(found_orders),
            })

    def _reconcile_terminal_filled_order_intents(self) -> None:
        """Repair a lost applied marker only when exchange and durable state agree.

        A process can stop after persisting a filled trade or position but
        before setting the intent's applied bit. Never infer success from the
        balance alone: require the exact terminal exchange order and its
        corresponding durable BUY position or SELL ledger row.
        """
        list_intents = getattr(self.risk_manager.store, "list_order_intents", None)
        list_trades = getattr(self.risk_manager.store, "list_trades", None)
        if not callable(list_intents) or not callable(list_trades):
            return
        intents = [intent for intent in list_intents(5000)
                   if isinstance(intent, dict) and not intent.get("applied")
                   and str(intent.get("state", "")).upper() in {"FILLED", "PARTIAL_CLOSED"}]
        # Avoid loading the full history on routine account checks when only
        # BUY intents need recovery (their position is already the evidence).
        needs_sell_ledger = any(str(intent.get("side", "")).lower() == "sell" for intent in intents)
        trades = list_trades(20000) if needs_sell_ledger else []
        for intent in intents:
            symbol = str(intent.get("symbol") or "")
            side = str(intent.get("side") or "").lower()
            order_id = str(intent.get("exchange_order_id") or "")
            if not symbol or side not in {"buy", "sell"} or not order_id:
                continue
            order = self.exchange.fetch_order(order_id, symbol)
            if (not isinstance(order, dict) or str(order.get("id") or "") != order_id
                    or str(order.get("symbol") or "") != symbol
                    or str(order.get("side") or "").lower() != side
                    or str(order.get("status") or "").lower() != "closed"):
                continue
            try:
                exchange_filled = Decimal(str(order.get("filled")))
                journal_filled = Decimal(str(intent.get("filled")))
            except (InvalidOperation, TypeError, ValueError):
                continue
            if (not exchange_filled.is_finite() or not journal_filled.is_finite()
                    or exchange_filled <= 0 or exchange_filled != journal_filled):
                continue
            if side == "buy":
                position_matches = any(
                    position_symbol == symbol and
                    str(getattr(position, "order_id", "") or "") == order_id
                    for position_symbol, position in self.risk_manager.open_positions.items()
                )
                trade_matches = False
            else:
                matches = [trade for trade in trades if isinstance(trade, dict)
                           and str(trade.get("action", "")).upper() == "SELL"
                           and str(trade.get("symbol") or "") == symbol
                           and str(trade.get("order_id") or "") == order_id]
                position_matches = False
                trade_matches = len(matches) == 1
                if not matches and symbol not in self.risk_manager.open_positions:
                    trade_matches = self._recover_missing_filled_sell_trade(intent, order)
                    if trade_matches:
                        trades = list_trades(20000)
            if position_matches or trade_matches:
                self.risk_manager.store.mark_order_applied(str(intent.get("client_order_id") or ""))
                self.risk_manager.store.append_event("filled_order_application_recovered", {
                    "symbol": symbol, "side": side, "order_id": order_id,
                    "evidence": "exchange_order_and_durable_position" if side == "buy"
                    else "exchange_order_and_durable_sell_row",
                })

    def _recover_missing_filled_sell_trade(self, intent: dict, order: dict) -> bool:
        """Rebuild a full SELL row after a crash between position save and ledger write.

        Partial exits and ambiguous snapshots stay unresolved for operator
        review. A reconstructed row requires a terminal full fill whose order
        identity, quantity precision, market, and saved entry snapshot agree.
        """
        symbol = str(intent.get("symbol") or "")
        order_id = str(intent.get("exchange_order_id") or "")
        request = intent.get("request_json") or {}
        if isinstance(request, str):
            try:
                request = json.loads(request)
            except json.JSONDecodeError:
                return False
        snapshot = request.get("position_snapshot") if isinstance(request, dict) else None
        if not isinstance(snapshot, dict) or str(snapshot.get("symbol") or "") != symbol:
            return False
        try:
            snapshot_amount = Decimal(str(snapshot.get("amount")))
            requested_amount = Decimal(str(intent.get("amount")))
            order_amount = Decimal(str(order.get("amount")))
            filled = Decimal(str(order.get("filled")))
            entry_price = Decimal(str(snapshot.get("entry_price")))
            entry_fee = Decimal(str(snapshot.get("entry_fee_quote", 0)))
            precise_amount = Decimal(str(self.exchange.amount_to_precision(symbol, snapshot_amount)))
            fill_price = float(order.get("average") or order.get("price") or 0)
            if (not all(value.is_finite() for value in (
                    snapshot_amount, requested_amount, order_amount, filled,
                    entry_price, entry_fee, precise_amount))
                    or snapshot_amount <= 0 or requested_amount != snapshot_amount
                    or order_amount != precise_amount or filled != order_amount
                    or entry_price <= 0 or entry_fee < 0
                    or not math.isfinite(fill_price) or fill_price <= 0):
                return False
            client_id = str(intent.get("client_order_id") or "")
            exchange_client_id = str(order.get("clientOrderId") or (order.get("info") or {}).get("clientOrderId") or "")
            if exchange_client_id and exchange_client_id != client_id:
                return False
            sell_fee = self._resolve_fee_quote_cost(order, symbol, fill_price)
        except (InvalidOperation, TypeError, ValueError, ArithmeticError):
            return False
        if filled > snapshot_amount:
            return False
        entry_fee_allocated = entry_fee * filled / snapshot_amount
        accounting_complete = bool(snapshot.get("accounting_complete", True)) and sell_fee is not None
        if accounting_complete:
            fee_total = float(entry_fee_allocated) + float(sell_fee)
            pnl = (fill_price - float(entry_price)) * float(filled) - fee_total
            pnl_pct = pnl / (float(entry_price) * float(filled)) * 100
        else:
            fee_total = pnl = pnl_pct = None
        exit_time = datetime.now(timezone.utc).isoformat()
        exit_policy = str(snapshot.get("exit_policy") or "risk_managed")
        strategy = {
            "ema72_signal": "macro_donchian_ema72",
            "downtrend_rsi_recovery": "downtrend_rsi_recovery_testnet",
            "risk_managed": "risk_managed",
        }.get(exit_policy, exit_policy)
        distance = float(entry_price) - float(snapshot.get("stop_loss_price") or 0)
        payload = {
            "action": "SELL", "symbol": symbol, "price": fill_price,
            "amount": float(filled), "entry_price": float(entry_price),
            "entry_time": str(snapshot.get("entry_time") or ""),
            "entry_order_id": str(snapshot.get("order_id") or ""),
            "timestamp": exit_time, "pnl": pnl, "pnl_pct": pnl_pct,
            "fee": fee_total, "accounting_complete": accounting_complete,
            "order_id": order_id,
            "reason": "Recovered confirmed Binance sell after worker restart",
            "strategy": strategy, "route": str(snapshot.get("route") or ""),
            "regime": str(snapshot.get("regime") or ""),
            "r_multiple": ((fill_price - float(entry_price)) / distance
                           if distance > 0 else None),
            "simulated": bool(snapshot.get("simulated", False)),
        }
        self.risk_manager.store.append_trade(payload)
        self.risk_manager._load_trade_history()
        # The original close may have stopped before daily risk counters were
        # persisted. Keep the account halted for an explicit review instead
        # of clearing a reconciliation halt and silently resuming entries.
        self.risk_manager.halt(
            f"Confirmed sell for {symbol} was rebuilt after restart; review trade accounting and risk state before resuming"
        )
        return True

    @staticmethod
    def _protective_stop_trigger(order: dict):
        info = order.get("info") if isinstance(order.get("info"), dict) else {}
        return next((value for value in (
            order.get("stopPrice"), order.get("triggerPrice"), order.get("stopLossPrice"),
            info.get("stopPrice"), info.get("triggerPrice"),
        ) if value not in (None, "")), None)

    def _reconcile_exchange_state(
        self, *, allow_manual_review_rebaseline: bool = False,
        allow_demo_reset_rebaseline: bool = False,
        demo_balance_review_asset: str | None = None,
        require_protective_stop_for: str | None = None,
        require_verified_stops: tuple[str, ...] = (),
    ) -> bool:
        """Block all order activity until authenticated account state matches local state."""
        try:
            balance, open_orders = self.exchange.fetch_account_snapshot()
            if (not isinstance(balance, dict) or not isinstance(balance.get("total"), dict)
                    or not isinstance(open_orders, list)):
                raise ValueError("exchange account snapshot is invalid")
            # Cache the authenticated balance as soon as it is obtained. The
            # later order/position checks can fail while this snapshot is
            # still valid for display and equity risk monitoring.
            if isinstance(balance, dict) and isinstance(balance.get("total"), dict):
                self._last_account_balance = balance
            self.exchange.exchange.load_markets()
            totals = balance.get("total", {}) or {}
            configured = {pair.strip(): pair.strip().split("/")[0] for pair in self.config.strategy.trading_pairs}
            baseline = self.risk_manager.store.read_state("baseline_asset_balances")
            if baseline is not None and not isinstance(baseline, dict):
                raise ValueError("saved account baseline is invalid")
            # Validate inputs before any reset, environment-switch, or initial
            # baseline write. A corrupt snapshot must never become durable state.
            for base in set(configured.values()):
                try:
                    current_total = Decimal(str(totals.get(base) or 0))
                    baseline_total = Decimal(str(baseline.get(base, "0"))) if baseline is not None else Decimal(0)
                except (InvalidOperation, TypeError, ValueError):
                    raise ValueError(f"account balance or baseline is invalid for configured asset {base}")
                if (not current_total.is_finite() or current_total < 0
                        or not baseline_total.is_finite() or baseline_total < 0):
                    raise ValueError(f"account balance or baseline is invalid for configured asset {base}")
            current_environment = (
                self.config.exchange.paper_environment
                if self.config.exchange.paper_trading else "live"
            )
            persisted_environment = self.risk_manager.store.read_state("paper_environment")
            if allow_demo_reset_rebaseline:
                if not (self.config.exchange.paper_trading and current_environment == "demo"):
                    raise ValueError("Demo reset review is available only for Binance Demo paper trading")
                if getattr(self.exchange, "is_fallback_simulated", False):
                    raise ValueError("Demo reset review requires a verified Binance Demo account, not the simulated fallback")
                if persisted_environment != current_environment:
                    raise ValueError("Demo account environment changed; use the environment review flow")
                if self.risk_manager.open_positions or self.risk_manager.store.unresolved_orders() or open_orders:
                    raise ValueError("Demo reset review requires no bot positions, unresolved orders, or exchange open orders")
                demo_cash = Decimal(str(totals.get("USDT") or 0))
                if not demo_cash.is_finite() or demo_cash <= 0:
                    raise ValueError("Demo reset review requires a valid positive USDT balance")
                previous_baseline = baseline if isinstance(baseline, dict) else {}
                reset_baseline = {base: str(totals.get(base) or 0) for base in set(configured.values())}
                self.risk_manager.store.write_state("baseline_asset_balances", reset_baseline)
                self.risk_manager.store.append_event("demo_account_reset_balance_baselined", {
                    "environment": current_environment,
                    "previous_baseline": previous_baseline,
                    "new_baseline": reset_baseline,
                    "open_positions": 0,
                    "unresolved_orders": 0,
                    "exchange_open_orders": 0,
                })
                baseline = reset_baseline
            if persisted_environment is None:
                # Establish an origin marker on the current paper profile before any switch.
                self.risk_manager.store.write_state("paper_environment", current_environment)
                self.risk_manager.store.append_event("paper_environment_baselined", {
                    "environment": current_environment,
                    "existing_baseline": baseline is not None,
                })
            elif persisted_environment != current_environment:
                unresolved = self.risk_manager.store.unresolved_orders()
                if (not self.config.exchange.paper_trading or self.risk_manager.open_positions
                        or unresolved or open_orders):
                    raise ValueError(
                        "Paper environment changed while positions or orders exist; reconcile before switching"
                    )
                demo_equity = Decimal(str(totals.get("USDT") or 0))
                if not demo_equity.is_finite() or demo_equity <= 0:
                    raise ValueError("New paper account has no valid USDT equity for risk initialization")
                next_baseline = {base: str(totals.get(base) or 0) for base in set(configured.values())}
                # Save the account-specific baseline first; marker is written last so a crash retries safely.
                self.risk_manager.store.write_state("baseline_asset_balances", next_baseline)
                self.risk_manager.rebase_for_paper_environment(float(demo_equity))
                self.risk_manager.set_exit_only()
                self.risk_manager.store.append_event("paper_environment_changed", {
                    "from": str(persisted_environment), "to": current_environment,
                    "positions": 0, "unresolved_orders": 0, "exchange_open_orders": 0,
                    "risk_equity_rebased": True, "entries_paused_for_review": True,
                })
                self.risk_manager.store.write_state("paper_environment", current_environment)
                baseline = next_baseline
            if baseline is None:
                if (self.risk_manager.open_positions or self.risk_manager.store.unresolved_orders()
                        or open_orders):
                    raise ValueError(
                        "cannot establish account baseline while positions or unresolved orders exist"
                    )
                baseline = {base: str(totals.get(base) or 0) for base in set(configured.values())}
                self.risk_manager.store.write_state("baseline_asset_balances", baseline)
            tolerances = {}
            amount_steps = {}
            amount_steps_by_symbol = {}
            for symbol, base in configured.items():
                market = self.exchange.exchange.market(symbol)
                precision = market.get("precision", {}).get("amount")
                precision_mode = getattr(self.exchange.exchange, "precisionMode", None)
                tick_size_mode = getattr(self.exchange.exchange, "TICK_SIZE", 4)
                decimal_places_mode = getattr(self.exchange.exchange, "DECIMAL_PLACES", 2)
                significant_digits_mode = getattr(self.exchange.exchange, "SIGNIFICANT_DIGITS", 3)
                if not isinstance(tick_size_mode, int):
                    tick_size_mode = 4
                if not isinstance(decimal_places_mode, int):
                    decimal_places_mode = 2
                if not isinstance(significant_digits_mode, int):
                    significant_digits_mode = 3
                if precision_mode == tick_size_mode and precision is not None:
                    amount_steps[base] = Decimal(str(precision))
                elif precision_mode == decimal_places_mode and precision is not None:
                    amount_steps[base] = Decimal(1).scaleb(-int(precision))
                elif precision_mode == significant_digits_mode and precision is not None:
                    reference = Decimal(str(
                        self.risk_manager.open_positions[symbol].amount
                        if symbol in self.risk_manager.open_positions
                        else totals.get(base) or 1
                    ))
                    if not reference.is_finite() or reference <= 0:
                        reference = Decimal("1")
                    normalized = Decimal(str(self.exchange.amount_to_precision(symbol, reference)))
                    if not normalized.is_finite() or normalized <= 0 or int(precision) <= 0:
                        raise ValueError(f"invalid significant-digit amount precision for {base}")
                    amount_steps[base] = Decimal(1).scaleb(normalized.adjusted() - int(precision) + 1)
                else:
                    raise ValueError(f"unsupported amount precision mode for configured asset {base}")
                step = amount_steps[base]
                if not step.is_finite() or step <= 0:
                    raise ValueError(f"invalid amount precision for configured asset {base}")
                amount_steps_by_symbol[symbol] = step
                # Multiple configured markets can share one base asset. Their
                # individual amount rounding contributes to the account-level
                # tolerance, so accumulate instead of letting the last pair win.
                tolerances[base] = tolerances.get(base, Decimal(0)) + step / 2
                amount_steps[base] = max(amount_steps.get(base, Decimal(0)), step)
            symbols_by_base = {}
            for symbol, base in configured.items():
                symbols_by_base.setdefault(base, []).append(symbol)
            if demo_balance_review_asset is not None:
                if not (self.config.exchange.paper_trading and self.config.exchange.paper_environment == "demo"):
                    raise ValueError("balance review is available only for Binance Demo")
                if self.risk_manager.store.unresolved_orders() or open_orders:
                    raise ValueError("balance review requires no unresolved or open exchange orders")
                mismatches = []
                for base, base_symbols in symbols_by_base.items():
                    actual = Decimal(str(totals.get(base) or 0))
                    baseline_balance = Decimal(str(baseline.get(base, "0")))
                    local_balance = sum((Decimal(str(self.risk_manager.open_positions[symbol].amount))
                                         for symbol in base_symbols if symbol in self.risk_manager.open_positions), Decimal(0))
                    expected_balance = baseline_balance + local_balance
                    if (not actual.is_finite() or actual < 0 or not baseline_balance.is_finite()
                            or baseline_balance < 0 or not local_balance.is_finite() or local_balance < 0):
                        raise ValueError(f"balance review found an invalid {base} balance")
                    if abs(actual - expected_balance) > tolerances[base]:
                        mismatches.append(base)
                if set(mismatches) != {demo_balance_review_asset}:
                    raise ValueError("balance review is blocked unless exactly the selected asset has a mismatch")
            expected_stop_ids = {
                str(position.stop_order_id): symbol
                for symbol, position in self.risk_manager.open_positions.items()
                if position.stop_order_id
            }
            expected_stop_client_ids = {
                str(position.stop_client_order_id): symbol
                for symbol, position in self.risk_manager.open_positions.items()
                if position.stop_client_order_id
            }
            if (len(expected_stop_ids) != sum(bool(position.stop_order_id)
                    for position in self.risk_manager.open_positions.values())
                    or len(expected_stop_client_ids) != sum(bool(position.stop_client_order_id)
                    for position in self.risk_manager.open_positions.values())):
                raise ValueError("tracked positions contain duplicate protective stop identifiers")
            seen_stops = set()
            for order in open_orders:
                if not isinstance(order, dict):
                    raise ValueError("exchange returned an invalid open protective order")
                order_id = str(order.get("id", ""))
                client_id = str(order.get("clientOrderId", ""))
                id_symbol = expected_stop_ids.get(order_id) if order_id else None
                client_symbol = expected_stop_client_ids.get(client_id) if client_id else None
                symbol = id_symbol or client_symbol
                if not symbol:
                    raise ValueError("unreconciled open order exists on the account")
                if id_symbol and client_symbol and id_symbol != client_symbol:
                    raise ValueError("protective stop order identifiers point to different positions")
                position = self.risk_manager.open_positions.get(symbol)
                if position is None:
                    raise ValueError("unreconciled open order exists on the account")
                if ((order_id and order_id != str(position.stop_order_id or ""))
                        or (client_id and client_id != str(position.stop_client_order_id or ""))):
                    raise ValueError(f"protective stop order identifiers do not match tracked position {symbol}")
                base = configured.get(symbol, symbol.split("/")[0] if "/" in symbol else symbol)
                try:
                    order_amount = Decimal(str(order.get("amount")))
                    filled_amount = Decimal(str(order.get("filled") or 0))
                    expected_amount = Decimal(str(self.exchange.amount_to_precision(symbol, position.amount)))
                except (InvalidOperation, TypeError, ValueError):
                    raise ValueError(f"protective stop order quantity is invalid for {symbol}")
                if (str(order.get("symbol", "")) != symbol
                        or str(order.get("side", "")).lower() != "sell"
                        or not order_amount.is_finite() or order_amount <= 0
                        or order_amount != expected_amount
                        or not filled_amount.is_finite() or filled_amount != 0):
                    raise ValueError(f"protective stop order does not match tracked position {symbol}")
                trigger_value = self._protective_stop_trigger(order)
                if (symbol == require_protective_stop_for or symbol in require_verified_stops) and trigger_value is None:
                    raise ValueError(f"protective stop trigger could not be verified for {symbol}")
                if trigger_value is not None:
                    try:
                        observed_trigger = Decimal(str(trigger_value))
                        expected_trigger = Decimal(str(self.exchange.price_to_precision(
                            symbol, position.stop_loss_price
                        )))
                    except (InvalidOperation, TypeError, ValueError):
                        raise ValueError(f"protective stop trigger is invalid for {symbol}")
                    if (not observed_trigger.is_finite() or observed_trigger <= 0
                            or observed_trigger != expected_trigger):
                        raise ValueError(f"protective stop trigger does not match tracked position {symbol}")
                if symbol in seen_stops:
                    raise ValueError(f"multiple active protective stops exist for {symbol}")
                seen_stops.add(symbol)
            for symbol, position in list(self.risk_manager.open_positions.items()):
                # Derive the base asset from the current position's symbol. The
                # precision loop above leaves `base` bound to the last configured
                # pair, which would otherwise mis-attribute this position's
                # balance and tolerance checks to the wrong asset.
                base = configured.get(symbol, symbol.split("/")[0] if "/" in symbol else symbol)
                if position.stop_policy == "operator_no_stop":
                    if position.stop_order_id or position.stop_client_order_id:
                        raise ValueError(f"no-stop manual position {symbol} unexpectedly has a saved stop order")
                    continue
                if not position.stop_order_id or not position.stop_client_order_id:
                    raise ValueError(f"tracked position {symbol} has no persisted exchange stop")
                if symbol in seen_stops:
                    continue
                stop = self.exchange.fetch_order(position.stop_order_id, symbol)
                if str(stop.get("status", "")).lower() == "closed":
                    filled = Decimal(str(stop.get("filled") or 0))
                    ordered = Decimal(str(stop.get("amount") or 0))
                    stop_side = str(stop.get("side", "")).lower()
                    local_amount = Decimal(str(position.amount))
                    expected_order_amount = Decimal(str(self.exchange.amount_to_precision(symbol, position.amount)))
                    if (not filled.is_finite() or not ordered.is_finite()
                            or filled <= 0 or ordered <= 0
                            or stop_side != "sell"
                            or ordered != expected_order_amount
                            or ordered > local_amount
                            or filled > ordered + tolerances[base]):
                        raise ValueError(f"filled stop order quantity is invalid for {symbol}")
                    if filled >= ordered * Decimal("0.99999999"):
                        price = float(stop.get("average") or stop.get("price") or 0)
                        if not math.isfinite(price) or price <= 0:
                            raise ValueError(f"triggered stop for {symbol} lacks a valid fill price")
                        base_total = Decimal(str(totals.get(base) or 0))
                        baseline_total = Decimal(str(baseline.get(base, "0")))
                        residual = base_total - baseline_total
                        expected_residual = local_amount - filled
                        baseline_known = base in baseline
                        if (not base_total.is_finite() or not residual.is_finite()
                                or not expected_residual.is_finite()
                                or (baseline_known and base_total < baseline_total)
                                or expected_residual < 0
                                or (baseline_known and expected_residual > amount_steps_by_symbol[symbol] + tolerances[base])
                                or (baseline_known and residual > expected_residual + amount_steps_by_symbol[symbol] + tolerances[base])):
                            raise ValueError(f"filled stop for {symbol} left an unexpected remaining balance")
                        # If this asset was absent from the account baseline, its
                        # starting inventory is unknown (for example, the pair
                        # may have been added after initial setup). Preserve the
                        # exchange's actual remainder, mark this trade's quantity
                        # accounting incomplete, and require explicit review.
                        # Otherwise, only accept the sub-step residue explained by
                        # Binance's amount precision rounding.
                        if not baseline_known:
                            self.risk_manager.mark_position_accounting_incomplete(symbol)
                        updated_baseline = dict(baseline)
                        updated_baseline[base] = str(base_total)
                        self.risk_manager.store.write_state("baseline_asset_balances", updated_baseline)
                        fee_cost = self._resolve_fee_quote_cost(stop, symbol, price)
                        routine_stop_fill = False
                        if (self._verified_demo_mode() and baseline_known and position.accounting_complete
                                and fee_cost is not None and filled == ordered
                                and str(stop.get("id") or "") == str(position.stop_order_id)
                                and str(stop.get("symbol") or "") == symbol
                                and not any(other != symbol and other.split("/", 1)[0] == base
                                            for other in self.risk_manager.open_positions)):
                            net, commissions_verified = self._resolve_net_base_filled(stop, symbol)
                            if commissions_verified and net is not None:
                                after_fee = expected_residual - (filled - net)
                                routine_stop_fill = (after_fee >= 0 and abs(residual - after_fee) <= Decimal("0.00000002"))
                        record = self.risk_manager.close_position(
                            symbol, price, "Exchange-native stop-loss filled", fee_cost=fee_cost,
                            closed_amount=float(filled),
                        )
                        if not record:
                            raise ValueError(f"triggered stop for {symbol} could not be persisted")
                        self._log_closed_trade(record, record.reason, price, str(stop.get("id", position.stop_order_id)))
                        self.risk_manager.store.append_event("protective_stop_filled", {
                            "symbol": symbol, "order_id": str(stop.get("id", position.stop_order_id)),
                            "filled": str(filled), "average": str(price),
                            "remaining": str(residual if baseline_known else base_total),
                            "baseline_updated": True,
                            "baseline_was_missing": not baseline_known,
                            "unattributed_balance": str(base_total) if not baseline_known else None,
                            "accounting_complete": record.accounting_complete,
                            "routine_confirmed_exit": routine_stop_fill and record.accounting_complete,
                        })
                        if routine_stop_fill and record.accounting_complete:
                            baseline = updated_baseline
                            continue  # Verify every remaining asset and order before allowing entries.
                        self.risk_manager.halt(f"Exchange stop filled for {symbol}; manual review required before resuming")
                        self._last_account_balance = balance
                        return False
                raise ValueError(f"persisted exchange stop for {symbol} is missing or not fully filled")
            # Repair a crash-interrupted trade row before inventory checks so
            # the reconstructed exit can be included in the same account
            # reconciliation pass. Any balance mismatch below still fails
            # closed and keeps trading halted.
            self._reconcile_terminal_filled_order_intents()
            fee_adjustment_requires_review = False
            for base, base_symbols in symbols_by_base.items():
                reported = Decimal(str(totals.get(base) or 0))
                if not reported.is_finite() or reported < 0:
                    raise ValueError(f"account balance is invalid for configured asset {base}")
                local = sum((Decimal(str(self.risk_manager.open_positions[symbol].amount))
                             for symbol in base_symbols if symbol in self.risk_manager.open_positions), Decimal(0))
                expected = Decimal(str(baseline.get(base, "0"))) + local
                if abs(reported - expected) > tolerances[base]:
                    fee_adjusted, verified_fee_amount, routine_fee = self._reconcile_verified_fee_asset_mismatch(
                        base, reported, expected, baseline, local, tolerances, open_orders,
                    )
                    if fee_adjusted:
                        fee_adjustment_requires_review = fee_adjustment_requires_review or not routine_fee
                        local = sum((Decimal(str(self.risk_manager.open_positions[symbol].amount))
                                     for symbol in base_symbols if symbol in self.risk_manager.open_positions), Decimal(0))
                        expected = Decimal(str(baseline.get(base, "0"))) + local
                    if abs(reported - expected) <= tolerances[base]:
                        continue
                    pending_stop = self._pending_unbaselined_stop_review()
                    pending_details = pending_stop.get("details", {}) if pending_stop else {}
                    pending_symbol = str(pending_details.get("symbol", ""))
                    may_rebaseline = (
                        allow_manual_review_rebaseline
                        and pending_stop is not None
                        and pending_symbol in base_symbols
                        and not self.risk_manager.open_positions
                        and not self.risk_manager.store.unresolved_orders()
                        and not open_orders
                        and reported.is_finite()
                        and reported >= 0
                    )
                    may_review_demo_balance = (
                        demo_balance_review_asset == base
                        and self.config.exchange.paper_trading
                        and self.config.exchange.paper_environment == "demo"
                        and not self.risk_manager.store.unresolved_orders()
                        and not open_orders
                    )
                    # Auto-record untradable dust: an excess below the exchange's
                    # minimum notional can never be sold, so re-baseline it instead
                    # of failing reconciliation forever. Only when flat with no
                    # unresolved or open exchange orders.
                    excess = reported - expected
                    dust_auto_sweep = (
                        not may_rebaseline
                        and not may_review_demo_balance
                        and excess.is_finite()
                        and excess > 0
                        and not self.risk_manager.open_positions
                        and not self.risk_manager.store.unresolved_orders()
                        and not open_orders
                        and self._below_minimum_notional(symbol, excess)
                    )
                    if not may_rebaseline and not may_review_demo_balance and not dust_auto_sweep:
                        fee_note = (
                            f"; verified third-asset fees={verified_fee_amount} {base} did not explain the full difference"
                            if verified_fee_amount is not None else ""
                        )
                        raise ValueError(
                            f"balance mismatch for configured asset {base}: reported={reported}; "
                            f"expected={expected}; difference={reported - expected}{fee_note}"
                        )
                    symbol = pending_symbol if may_rebaseline else base_symbols[0]
                    previous = str(baseline.get(base, "0"))
                    if may_review_demo_balance:
                        local_balance = sum((Decimal(str(self.risk_manager.open_positions[s].amount))
                                             for s in base_symbols if s in self.risk_manager.open_positions), Decimal(0))
                        adjusted_baseline = reported - local_balance
                        if not adjusted_baseline.is_finite() or adjusted_baseline < 0:
                            raise ValueError(f"reviewed {base} wallet balance is below the tracked position amount")
                        reviewer = getattr(self.risk_manager.store, "review_demo_asset_balance", None)
                        review_details = {
                            "asset": base,
                            "previous_baseline": previous,
                            "account_balance": str(reported),
                            "tracked_position_balance": str(local_balance),
                            "new_baseline": str(adjusted_baseline),
                            "expected_balance_before": str(expected),
                            "difference": str(reported - expected),
                            "operator_review": True,
                            "entries_remain_paused": True,
                            "positions_preserved": True,
                        }
                        if not callable(reviewer) or not reviewer(
                                asset=base, expected_baseline=dict(baseline),
                                new_baseline=str(adjusted_baseline), details=review_details):
                            raise ValueError("Demo balance review could not be saved atomically; refresh and retry")
                        baseline = dict(baseline)
                        baseline[base] = str(adjusted_baseline)
                    else:
                        baseline = dict(baseline)
                        baseline[base] = str(reported)
                        self.risk_manager.store.write_state("baseline_asset_balances", baseline)
                    if may_rebaseline:
                        self.risk_manager.store.append_event("protective_stop_balance_rebased_after_review", {
                            "symbol": symbol,
                            "previous_baseline": previous,
                            "account_balance": str(reported),
                            "difference": str(reported - Decimal(previous)),
                            "stop_order_id": str(pending_details.get("order_id", "")),
                            "operator_review": True,
                        })
                    elif may_review_demo_balance:
                        pass  # The baseline update and this audit event were committed atomically above.
                    else:
                        self.risk_manager.store.append_event("dust_balance_rebased", {
                            "symbol": symbol,
                            "previous_baseline": previous,
                            "account_balance": str(reported),
                            "difference": str(excess),
                            "below_minimum_notional": True,
                        })
            self._reconcile_terminal_no_fill_order_intents()
            if self.risk_manager.store.unresolved_orders():
                raise ValueError("unresolved local order intent exists")
            self._last_account_balance = balance
            self._last_account_error = ""
            self._last_reconciliation_ok = True
            self._last_reconciliation_alert_signature = None
            self.risk_manager.resume_after_reconciliation()
            if fee_adjustment_requires_review:
                self.risk_manager.set_exit_only()
                if not self.risk_manager._is_halted:
                    self.risk_manager.halt(
                        "Verified Binance fee asset balance reconciled; operator review required before resuming"
                    )
            return True
        except Exception as exc:
            self._last_reconciliation_ok = False
            safe_value_error_prefixes = (
                "Demo reset review is available only for Binance Demo paper trading",
                "Demo reset review requires a verified Binance Demo account",
                "Demo account environment changed; use the environment review flow",
                "Demo reset review requires no bot positions, unresolved orders, or exchange open orders",
                "Demo reset review requires a valid positive USDT balance",
                "Paper environment changed while positions or orders exist",
                "New paper account has no valid USDT equity",
                "baseline asset balances are missing while local positions exist",
                "cannot establish account baseline while positions or unresolved orders exist",
                "exchange account snapshot is invalid",
                "saved account baseline is invalid",
                "account balance or baseline is invalid for configured asset ",
                "invalid amount precision for configured asset ",
                "account balance is invalid for configured asset ",
                "unreconciled open order exists on the account",
                "tracked positions contain duplicate protective stop identifiers",
                "exchange returned an invalid open protective order",
                "protective stop order identifiers point to different positions",
                "protective stop order identifiers do not match tracked position ",
                "protective stop order quantity is invalid for ",
                "protective stop order does not match tracked position ",
                "protective stop trigger is invalid for ",
                "protective stop trigger does not match tracked position ",
                "protective stop trigger could not be verified for ",
                "multiple active protective stops exist for ",
                "tracked position ",
                "filled stop order quantity is invalid for ",
                "triggered stop for ",
                "filled stop for ",
                "persisted exchange stop for ",
                "balance mismatch for configured asset ",
                "unresolved local order intent exists",
            )
            error_message = str(exc)
            safe_detail = (
                error_message[:240]
                if isinstance(exc, ValueError) and error_message.startswith(safe_value_error_prefixes)
                else type(exc).__name__
            )
            if isinstance(exc, AccountAccessError):
                self._last_account_error = str(exc)
                # Keep the durable halt in the reconciliation class so a
                # later clean private-account check can clear this transient
                # connectivity/authentication halt safely.
                reason = f"Exchange reconciliation failed: {safe_detail}"
            else:
                self._last_account_error = (
                    f"Account reconciliation failed ({safe_detail}). "
                    "Open Logs and match the reconciliation event to its timestamp."
                )
                reason = f"Exchange reconciliation failed: {safe_detail}"
            current_halt = self.risk_manager._halt_reason
            halt_callback_will_alert = False
            if current_halt == "Account equity valuation failed; operator review required":
                halt_callback_will_alert = not self.risk_manager._is_halted or current_halt != reason
                self.risk_manager.halt(reason)
            elif self.risk_manager._is_halted and not current_halt.startswith("Exchange reconciliation failed:"):
                # A transient API failure must not erase an earlier circuit
                # breaker, emergency-stop latch, or manual-review halt.
                self.risk_manager._save_daily_state()
            else:
                halt_callback_will_alert = not self.risk_manager._is_halted or current_halt != reason
                self.risk_manager.halt(reason)
            try:
                self.risk_manager.store.append_event("reconciliation_failed", {"reason": reason})
            except Exception:
                logger.critical("Could not append reconciliation failure to durable audit log")
            logger.error("Account state failed reconciliation; all new orders blocked: %s", safe_detail)
            # A drawdown/emergency halt may already be latched, so halt() will
            # correctly avoid repeating its callback. Still alert once when a
            # new reconciliation failure appears; suppress identical retries
            # from the periodic worker to avoid flooding the configured channel.
            if halt_callback_will_alert:
                self._last_reconciliation_alert_signature = reason
            elif getattr(self, "_last_reconciliation_alert_signature", None) != reason:
                self._last_reconciliation_alert_signature = reason
                notify = getattr(self, "_notify_safety_halt", None)
                if callable(notify):
                    try:
                        notify(
                            "Exchange account reconciliation failed: "
                            f"{safe_detail}. New entries remain blocked until the account is reviewed."
                        )
                    except Exception as notify_error:
                        logger.warning(
                            "Could not dispatch reconciliation safety alert (%s)",
                            type(notify_error).__name__,
                        )
            return False

    def _bot_managed_equity(self) -> Decimal:
        """Value only bot capital: quote cash plus bot-tracked open positions.

        Pre-existing exchange balances are recorded in baseline_asset_balances
        and are not bot positions. They must not drive this bot's drawdown
        circuit breaker or make Testnet seed assets appear to be deployed
        strategy capital.
        """
        if not isinstance(self._last_account_balance, dict):
            raise ValueError("account balance snapshot is unavailable")
        totals = self._last_account_balance.get("total", {}) or {}
        cash = Decimal(str(totals.get("USDT") or 0))
        if not cash.is_finite() or cash < 0:
            raise ValueError("USDT account balance is invalid")
        equity = cash
        for symbol, position in self.risk_manager.open_positions.items():
            amount = Decimal(str(position.amount))
            if not amount.is_finite() or amount <= 0:
                raise ValueError(f"tracked position amount is invalid for {symbol}")
            raw_price = self.exchange.get_current_price(symbol)
            if raw_price is None:
                raise ValueError(f"market valuation is unavailable for tracked position {symbol}")
            mark = Decimal(str(raw_price))
            if not mark.is_finite() or mark <= 0:
                raise ValueError(f"market valuation is invalid for tracked position {symbol}")
            equity += amount * mark
        if not equity.is_finite() or equity <= 0:
            raise ValueError("bot-managed equity is invalid")
        return equity

    def _simulated_wallet_active(self) -> bool:
        """True only when the exchange connector is operating a virtual wallet."""
        if getattr(self.exchange, "is_fallback_simulated", False) is True:
            return True
        is_sim = getattr(self.exchange, "_is_simulated", None)
        return bool(callable(is_sim) and is_sim() is True)

    def _verified_demo_mode(self) -> bool:
        config = getattr(getattr(self, "config", None), "exchange", None)
        return bool(getattr(config, "name", "") == "binance" and config.paper_trading
                    and config.paper_environment == "demo" and not self._simulated_wallet_active())

    def _cancel_exchange_stop(self, symbol: str) -> bool:
        position = self.risk_manager.open_positions.get(symbol)
        if not position or not position.stop_order_id:
            return True
        stop_id = position.stop_order_id
        if not self.exchange.cancel_order(stop_id, symbol):
            self.risk_manager.halt(f"Could not cancel exchange stop for {symbol}; operator reconciliation required")
            return False
        if not self.risk_manager.clear_exchange_stop(symbol):
            self.risk_manager.halt(f"Cancelled exchange stop reference could not be persisted for {symbol}")
            return False
        self.risk_manager.store.append_event("protective_stop_cancelled", {
            "symbol": symbol, "order_id": stop_id,
        })
        return True

    def _sell_was_not_submitted(self, symbol: str, decision_key: str) -> bool:
        """Allow stop restoration only when durable state proves no sell POST occurred."""
        client_id = self._client_order_id(symbol, "sell", str(decision_key))
        try:
            order = self.risk_manager.store.get_order(client_id)
        except Exception:
            return False
        return order is None or order.get("state") == "PENDING"

    @staticmethod
    def _confirmed_full_fill(order: dict, requested_amount: float) -> bool:
        """Accept only an explicit, complete market-order fill."""
        if not isinstance(order, dict) or order.get("status") != "closed":
            return False
        try:
            filled = Decimal(str(order.get("filled")))
            requested = Decimal(str(requested_amount))
            return (filled.is_finite() and requested.is_finite() and requested > 0
                    and requested * Decimal("0.99999999") <= filled <= requested * Decimal("1.00000001"))
        except (InvalidOperation, TypeError, ValueError):
            return False

    @staticmethod
    def _terminal_zero_fill(order: dict) -> bool:
        """Whether an exit is conclusively terminal with no fill to protect against."""
        if not isinstance(order, dict) or str(order.get("status", "")).lower() not in {
            "closed", "canceled", "rejected", "expired",
        }:
            return False
        try:
            filled = Decimal(str(order.get("filled") or 0))
            return filled.is_finite() and filled == 0
        except (InvalidOperation, TypeError, ValueError):
            return False

    @staticmethod
    def _post_fill_stop_risk(amount: float, entry_price: float, stop_price: float, entry_fee_quote: float, risk_cap: float) -> tuple[Decimal | None, bool]:
        """Return post-fill quote risk and whether it respects the configured cap."""
        try:
            values = [Decimal(str(value)) for value in (amount, entry_price, stop_price, entry_fee_quote, risk_cap)]
            amount_d, entry_d, stop_d, fee_d, cap_d = values
            if any(not value.is_finite() for value in values) or amount_d <= 0 or entry_d <= stop_d or stop_d <= 0 or fee_d < 0 or cap_d <= 0:
                return None, False
            risk = amount_d * (entry_d - stop_d) + fee_d
            return risk, risk <= cap_d
        except (InvalidOperation, TypeError, ValueError):
            return None, False

    @staticmethod
    def _order_fee_entries(order: dict) -> list[dict] | None:
        """Normalize an order response into ``{currency, cost}`` fee entries.

        Handles the three shapes CCXT may return (a ``fees`` list, a single
        ``fee`` dict, or Binance ``info.fills[].commission*``) and returns None
        when fee data is absent or malformed so callers fail closed instead of
        assuming a zero commission.
        """
        fees = order.get("fees")
        if fees is None:
            fee = order.get("fee")
            fees = [fee] if isinstance(fee, dict) else None
        if not fees:
            info = order.get("info") or {}
            if info.get("commissionAsset") is not None and info.get("commission") is not None:
                fees = [{"currency": info.get("commissionAsset"), "cost": info.get("commission")}]
        if not fees:
            fills = (order.get("info") or {}).get("fills")
            if isinstance(fills, list) and fills:
                fees = [{"currency": fill.get("commissionAsset"), "cost": fill.get("commission")} for fill in fills]
        if not fees:
            return None
        if not isinstance(fees, list) or any(not isinstance(fee, dict) for fee in fees):
            return None
        for fee in fees:
            if fee.get("currency") is None or fee.get("cost") is None:
                return None
        return fees

    @staticmethod
    def _net_base_filled(order: dict, symbol: str) -> Decimal | None:
        """Account for commission charged in the received base asset.

        Return None when the order response lacks fee data; silently assuming
        zero base commission would make local quantity disagree with the wallet.
        """
        base = symbol.split("/")[0]
        fees = TradingBot._order_fee_entries(order)
        if not fees:
            return None
        try:
            filled = Decimal(str(order.get("filled")))
            if not filled.is_finite() or filled <= 0:
                return None
            base_fee = Decimal("0")
            for fee in fees:
                cost = Decimal(str(fee["cost"]))
                if not cost.is_finite() or cost < 0:
                    return None
                if str(fee["currency"]) == base:
                    base_fee += cost
            net = filled - base_fee
            return net if net.is_finite() and net > 0 and net <= filled else None
        except (InvalidOperation, TypeError, ValueError, AttributeError):
            return None

    def _resolve_net_base_filled(self, order: dict, symbol: str) -> tuple[Decimal | None, bool]:
        """Resolve the sellable base quantity and whether fees were verified.

        Binance order responses can omit commissions even when the fill charged
        its fee in the received asset.  Use the private fill ledger first, then
        the bot's account baseline as a quantity cross-check.  Never use the
        gross executed quantity for a protective stop when the exchange wallet
        holds less than that quantity.
        """
        net = self._net_base_filled(order, symbol)
        if net is not None:
            return net, True

        base = symbol.split("/", 1)[0]
        order_id = order.get("id") or (order.get("info") or {}).get("orderId")
        try:
            expected = Decimal(str(order.get("filled")))
        except (InvalidOperation, TypeError, ValueError):
            return None, False
        if not expected.is_finite() or expected <= 0:
            return None, False

        # Reconcile the complete fill set before attributing any commission.
        try:
            fills = self.exchange.fetch_order_trades(str(order_id), symbol) if order_id else []
        except Exception as exc:
            logger.warning("Could not retrieve fills for quantity reconciliation on %s (%s)", symbol, type(exc).__name__)
            fills = []
        if isinstance(fills, list) and fills:
            total_filled = Decimal("0")
            base_fee = Decimal("0")
            complete = True
            try:
                for fill in fills:
                    if not isinstance(fill, dict):
                        complete = False
                        break
                    amount = Decimal(str(fill.get("amount")))
                    fees = self._order_fee_entries(fill)
                    if not amount.is_finite() or amount <= 0 or not fees:
                        complete = False
                        break
                    total_filled += amount
                    for fee in fees:
                        if fee.get("currency") is None or fee.get("cost") is None:
                            complete = False
                            break
                        cost = Decimal(str(fee["cost"]))
                        if not cost.is_finite() or cost < 0:
                            complete = False
                            break
                        if str(fee["currency"]) == base:
                            base_fee += cost
                    if not complete:
                        break
                tolerance = max(Decimal("0.0000000001"), expected * Decimal("0.00000001"))
                if complete and abs(total_filled - expected) <= tolerance:
                    net = expected - base_fee
                    if net.is_finite() and net > 0:
                        return net, True
            except (InvalidOperation, TypeError, ValueError, AttributeError):
                pass

        # A verified account delta is the fallback authority if the exchange
        # fill endpoint omits fee data.  It is also what prevents another
        # insufficient-balance stop rejection when commission was charged in
        # the base asset.  Refuse ambiguous attribution (missing baseline,
        # unrelated open orders, or a wallet increase larger than this fill).
        try:
            balance, open_orders = self.exchange.fetch_account_snapshot()
            baseline = self.risk_manager.store.read_state("baseline_asset_balances") or {}
            if base not in baseline or any(
                isinstance(item, dict) and str(item.get("symbol", "")) == symbol
                for item in open_orders
            ):
                return None, False
            starting = Decimal(str(baseline[base]))
            tracked_elsewhere = sum((
                Decimal(str(position.amount))
                for other_symbol, position in self.risk_manager.open_positions.items()
                if other_symbol != symbol and other_symbol.split("/", 1)[0] == base
            ), Decimal("0"))
            total = Decimal(str((balance.get("total") or {}).get(base) or 0))
            observed = total - starting - tracked_elsewhere
            if (not all(value.is_finite() for value in (starting, tracked_elsewhere, total, observed))
                    or observed <= 0 or observed > expected):
                return None, False
            return observed, False
        except Exception as exc:
            logger.warning("Could not reconcile net filled quantity for %s (%s)", symbol, type(exc).__name__)
            return None, False

    @staticmethod
    def _fee_quote_cost(order: dict, symbol: str, fill_price: float, third_asset_prices: dict[str, float] | None = None) -> float | None:
        """Convert reported fees into quote currency.

        Base fees use the fill price; third-asset fees (e.g. BNB) use the
        provided contemporaneous ``third_asset_prices`` mapping (currency ->
        price in quote). Any fee whose currency cannot be priced is ambiguous
        and returns None so the caller fails closed rather than miscounting.
        """
        base, quote = symbol.split("/", 1)
        fees = TradingBot._order_fee_entries(order)
        if not fees:
            return None
        third_asset_prices = third_asset_prices or {}
        total = Decimal("0")
        try:
            price = Decimal(str(fill_price))
            if not price.is_finite() or price <= 0:
                return None
            for fee in fees:
                if fee.get("cost") is None:
                    return None
                cost = Decimal(str(fee["cost"] or 0))
                currency = fee.get("currency")
                if not cost.is_finite() or cost < 0:
                    return None
                if currency == quote:
                    total += cost
                elif currency == base:
                    total += cost * price
                elif currency in third_asset_prices:
                    third_price = third_asset_prices[currency]
                    if third_price is None or not math.isfinite(float(third_price)) or float(third_price) <= 0:
                        return None
                    total += cost * Decimal(str(third_price))
                else:
                    # Fee conversion requires a contemporaneous third-asset quote.
                    return None
            result = float(total)
            return result if math.isfinite(result) else None
        except (InvalidOperation, TypeError, ValueError):
            return None

    def _third_asset_fee_prices(self, order: dict, symbol: str) -> dict[str, float]:
        """Resolve quote prices for any fee currency that is neither base nor quote."""
        base, quote = symbol.split("/", 1)
        fees = self._order_fee_entries(order)
        if not fees:
            return {}
        third = {fee.get("currency") for fee in fees if fee.get("currency") not in (base, quote)}
        prices: dict[str, float] = {}
        for currency in third:
            if not currency:
                continue
            try:
                price = self.exchange.get_current_price(f"{currency}/{quote}")
            except Exception:
                price = None
            if price is not None:
                try:
                    value = float(price)
                    if math.isfinite(value) and value > 0:
                        prices[currency] = value
                except (TypeError, ValueError):
                    continue
        return prices

    def _resolve_fee_quote_cost(self, order: dict, symbol: str, fill_price: float) -> float | None:
        """Use order fees, then verified per-fill fees; never assume missing fees are zero."""
        third_asset_prices = self._third_asset_fee_prices(order, symbol)
        fee_cost = self._fee_quote_cost(order, symbol, fill_price, third_asset_prices)
        if fee_cost is not None:
            return fee_cost
        if not isinstance(order, dict):
            return None
        order_id = order.get("id") or (order.get("info") or {}).get("orderId")
        filled_value = order.get("filled")
        if not order_id or filled_value is None:
            return None
        try:
            expected = Decimal(str(filled_value))
            if not expected.is_finite() or expected <= 0:
                return None
            fills = self.exchange.fetch_order_trades(str(order_id), symbol)
        except Exception as exc:
            logger.warning("Could not retrieve fills for fee reconciliation on %s (%s)", symbol, type(exc).__name__)
            return None
        if not isinstance(fills, list) or not fills:
            return None

        total_filled = Decimal("0")
        aggregated: dict[str, Decimal] = {}
        try:
            for fill in fills:
                if not isinstance(fill, dict):
                    return None
                amount = Decimal(str(fill.get("amount")))
                if not amount.is_finite() or amount <= 0:
                    return None
                total_filled += amount
                fees = fill.get("fees")
                if fees is None:
                    fee = fill.get("fee")
                    fees = [fee] if isinstance(fee, dict) else None
                if not isinstance(fees, list) or not fees:
                    return None
                for fee in fees:
                    if not isinstance(fee, dict) or fee.get("currency") is None or fee.get("cost") is None:
                        return None
                    currency = str(fee["currency"])
                    cost = Decimal(str(fee["cost"]))
                    if not cost.is_finite() or cost < 0:
                        return None
                    aggregated[currency] = aggregated.get(currency, Decimal("0")) + cost
            tolerance = max(Decimal("0.0000000001"), expected * Decimal("0.00000001"))
            if abs(total_filled - expected) > tolerance or not aggregated:
                return None
        except (InvalidOperation, TypeError, ValueError):
            return None

        verified_order = {
            "fees": [{"currency": currency, "cost": str(cost)} for currency, cost in aggregated.items()]
        }
        third_asset_prices = self._third_asset_fee_prices(verified_order, symbol)
        return self._fee_quote_cost(verified_order, symbol, fill_price, third_asset_prices)

    @staticmethod
    def _return_correlation(candles_a: list, candles_b: list) -> float | None:
        """Pearson correlation on aligned returns from closed candles only."""
        try:
            a = {int(row[0]): float(row[4]) for row in candles_a if len(row) >= 6}
            b = {int(row[0]): float(row[4]) for row in candles_b if len(row) >= 6}
            times = sorted(a.keys() & b.keys())
            if len(times) < 31:
                return None
            returns_a = np.diff([a[t] for t in times]) / np.asarray([a[t] for t in times[:-1]])
            returns_b = np.diff([b[t] for t in times]) / np.asarray([b[t] for t in times[:-1]])
            if not np.isfinite(returns_a).all() or not np.isfinite(returns_b).all():
                return None
            correlation = float(np.corrcoef(returns_a, returns_b)[0, 1])
            return correlation if math.isfinite(correlation) else None
        except (TypeError, ValueError, IndexError, ZeroDivisionError):
            return None

    def _has_correlated_open_position(self, symbol: str) -> tuple[bool, str]:
        """Block a new slot when a tracked holding is highly correlated."""
        if not self.risk_manager.open_positions:
            return False, ""
        candidate = self.exchange.fetch_closed_ohlcv(
            symbol, self.config.strategy.timeframe, max(60, self.config.strategy.lookback_candles)
        )
        if len(candidate) < 31:
            return True, "Not enough aligned closed candles to estimate portfolio correlation"
        for existing_symbol in self.risk_manager.open_positions:
            other = self.exchange.fetch_closed_ohlcv(
                existing_symbol, self.config.strategy.timeframe, max(60, self.config.strategy.lookback_candles)
            )
            correlation = self._return_correlation(candidate, other)
            if correlation is None:
                return True, f"Correlation data unavailable for {symbol} and {existing_symbol}"
            if correlation >= self.config.max_pairwise_correlation:
                return True, f"{symbol} is highly correlated with open position {existing_symbol} ({correlation:.2f})"
        return False, ""

    def _handle_buy_signal(self, signal, decision_key="manual"):
        """Process a BUY signal through risk checks and potentially buy."""
        symbol = signal.symbol
        indicators = signal.indicators if isinstance(signal.indicators, dict) else {}
        is_manual_operator = indicators.get("manual_operator") is True

        def block_manual(reason: str):
            if is_manual_operator:
                indicators["manual_block_reason"] = reason
            return None

        def block_entry(reason: str):
            if is_manual_operator:
                return block_manual(reason)
            try:
                self.risk_manager.store.append_event("bot_entry_blocked", {
                    "symbol": symbol,
                    "candle_timestamp": decision_key,
                    "timeframe": self.config.strategy.timeframe,
                    "strategy": indicators.get("strategy"),
                    "reason": reason[:500],
                })
            except Exception:
                logger.warning("Could not record entry block for %s", symbol)
            return None

        wide_candidate = not is_manual_operator and getattr(self.config.strategy, "name", "") == "wide_swings"
        if wide_candidate:
            if (not self._verified_demo_mode() or indicators.get("route") != "wide_swings"
                    or indicators.get("strategy") != "wide_swings" or symbol not in wide_swings.PAIRS):
                return block_entry("Wide Swings requires a verified Binance Spot Demo signal")
            if not 0 <= int(time.time()*1000)-indicators["candle_ms"]-wide_swings.HOUR <= wide_swings.ENTRY_WINDOW:
                return block_entry("Stale Wide Swings signal")
        # Get current portfolio value
        usdt_balance = self.exchange.get_usdt_balance()
        if usdt_balance <= 0:
            logger.warning(f"No USDT balance available for buying {symbol}")
            return block_entry("No available USDT balance for this order.")
        # Use managed equity (cash + tracked positions) as the single risk basis
        # so entry sizing and the daily-loss gate agree with the equity halt.
        # Fall back to free cash when an equity snapshot is unavailable (e.g. in
        # isolated tests or before the first reconciliation).
        try:
            entry_equity = float(self._bot_managed_equity())
        except Exception:
            entry_equity = usdt_balance

        # Keep the downtrend experiment to one position across the portfolio.
        recovery_candidate = (
            getattr(self.config.strategy, "name", "").strip().lower() == "dynamic_regime"
            and isinstance(signal.indicators, dict)
            and signal.indicators.get("strategy") == "downtrend_rsi_recovery_testnet"
        )
        if recovery_candidate and any(
            pos.exit_policy == "downtrend_rsi_recovery"
            for pos in self.risk_manager.open_positions.values()
        ):
            logger.info("Trade blocked for %s: one downtrend-recovery Testnet position is already open", symbol)
            return block_entry("The downtrend-recovery position limit is already full.")

        # Risk check: can we open a new position? The loss-budget route is
        # derived from the candidate strategy so a route-scoped consecutive-loss
        # halt (e.g. from the experimental downtrend route) never blocks the
        # independent uptrend EMA72 route.
        candidate_strategy_id = signal.indicators.get("strategy") if isinstance(signal.indicators, dict) else None
        entry_route = {
            "macro_donchian_ema72": "uptrend",
            "macro_trend_pullback": "uptrend",
            "downtrend_rsi_recovery_testnet": "downtrend",
            "wide_swings": "wide_swings",
        }.get(candidate_strategy_id, "legacy")
        can_trade, reason = self.risk_manager.can_open_position(
            symbol, entry_equity, route=entry_route
        )
        if not can_trade:
            logger.info(f"⏸ Trade blocked for {symbol}: {reason}")
            return block_entry(str(reason))

        correlated, correlation_reason = self._has_correlated_open_position(symbol)
        override_measured_correlation = (
            is_manual_operator
            and indicators.get("allow_correlated_manual") is True
            and str(correlation_reason).startswith(f"{symbol} is highly correlated with open position ")
        )
        if correlated and not override_measured_correlation:
            logger.info("⏸ Trade blocked for %s: %s", symbol, correlation_reason)
            if (is_manual_operator
                    and str(correlation_reason).startswith(f"{symbol} is highly correlated with open position ")):
                indicators["manual_correlation_confirmation_required"] = True
            return block_entry(str(correlation_reason))
        if override_measured_correlation:
            indicators["correlated_exposure_override_applied"] = True
            logger.warning("Operator accepted correlated exposure for one Demo manual buy: %s", correlation_reason)

        # Confidence check
        if signal.confidence < 0.5:
            logger.info(
                f"⏸ Signal too weak for {symbol}: "
                f"{signal.confidence:.0%} confidence (need ≥50%)"
            )
            return block_entry("Signal confidence is below the 50% entry threshold.")

        current_price = self.exchange.get_current_price(symbol)
        if current_price is None or current_price <= 0:
            return block_entry(f"No current Binance Demo price is available for {symbol}.")

        atr = signal.indicators.get("atr", 0.0)
        profile_name = getattr(self.config.strategy, "name", "combined").strip().lower()
        candidate_strategy = signal.indicators.get("strategy") if isinstance(signal.indicators, dict) else None
        operator_entry = indicators.get("manual_operator") is True
        ema72_candidate = not operator_entry and (profile_name == "macro_donchian_ema72" or (
            profile_name == "dynamic_regime" and candidate_strategy == "macro_donchian_ema72"
        ))
        pullback_candidate = not operator_entry and (profile_name == "macro_trend_pullback" or (
            profile_name == "dynamic_regime" and candidate_strategy == "macro_trend_pullback"
        ))
        recovery_candidate = not operator_entry and profile_name == "dynamic_regime" and candidate_strategy == "downtrend_rsi_recovery_testnet"
        managed_candidate = ema72_candidate or pullback_candidate or recovery_candidate or wide_candidate
        # Reserve headroom under the 0.20% strategy cap for entry fees and
        # rounded exchange quantities before the post-fill risk validation.
        risk_multiplier = 0.20 if recovery_candidate else 1.0
        if managed_candidate:
            public_price = self.exchange.get_public_market_data_price(symbol)
            if public_price is None or public_price <= 0:
                logger.warning("Entry blocked for %s: public market price is unavailable for paper price-parity check", symbol)
                return block_entry("Public Spot price is unavailable for the price-parity check.")
            divergence_pct = abs(current_price - public_price) / public_price * 100.0
            if divergence_pct > self.config.max_testnet_price_divergence_pct:
                logger.info(
                    "Entry blocked for %s: paper and public Spot prices differ by %.3f%% (limit %.3f%%)",
                    symbol, divergence_pct, self.config.max_testnet_price_divergence_pct,
                )
                return block_entry("Paper and public Spot prices differ beyond the configured limit.")
        swing_low = None
        if wide_candidate:
            if not math.isfinite(atr) or atr <= 0:
                return block_entry("Wide Swings volatility unavailable")
            stop_loss_price = wide_swings.stop_price(current_price,atr)
        elif managed_candidate:
            try:
                swing_low = float(signal.indicators["swing_low_5"])
                if not math.isfinite(swing_low) or swing_low <= 0:
                    raise ValueError("invalid prior swing low")
                stop_loss_price = max(swing_low, current_price * 0.96)
                if not 0 < stop_loss_price < current_price:
                    raise ValueError("strategy stop is not below the current price")
            except (KeyError, TypeError, ValueError, OverflowError):
                logger.warning("Entry blocked for %s because the strategy stop is unavailable or invalid", symbol)
                return block_entry("The strategy stop is unavailable or invalid.")
        else:
            stop_loss_price = self.risk_manager.calculate_stop_loss(current_price, atr=atr)
        amount = self.risk_manager.calculate_position_size(
            entry_equity, current_price, stop_loss_price,
            risk_multiplier=risk_multiplier,
            entry_fee_rate=wide_swings.FEE if wide_candidate else 0.001 if recovery_candidate else 0.0,
        )
        custom_quote_amount = indicators.get("manual_custom_quote_amount")
        if is_manual_operator and custom_quote_amount is not None:
            try:
                custom_quote = Decimal(str(custom_quote_amount))
                if not custom_quote.is_finite() or custom_quote <= 0:
                    return block_entry("Enter a Demo spend amount greater than zero.")
                amount = custom_quote / Decimal(str(current_price))
            except (InvalidOperation, TypeError, ValueError, ZeroDivisionError):
                return block_entry("The Demo spend amount is invalid. Re-enter it in USDT.")

        # Exchange rules and market quality are checked before any entry.
        try:
            amount = Decimal(self.exchange.amount_to_precision(symbol, amount))
            limits = self.exchange.get_market_limits(symbol)
            book = self.exchange.get_order_book(symbol)
            best_bid = Decimal(str(book["bids"][0][0]))
            best_ask = Decimal(str(book["asks"][0][0]))
            if not best_bid.is_finite() or not best_ask.is_finite() or best_bid <= 0 or best_ask < best_bid:
                raise ValueError("Invalid top of book")
            spread_bps = (best_ask - best_bid) / ((best_ask + best_bid) / 2) * Decimal(10000)
            if spread_bps > Decimal(str(self.config.max_spread_bps)):
                logger.info("Entry blocked for %s: spread %.2f bps exceeds configured limit", symbol, spread_bps)
                return block_entry(
                    f"Spread is {spread_bps:.1f} bps; the configured limit is {self.config.max_spread_bps:.1f} bps."
                )
            # Market-buy exposure is paid at the ask, while the initial sizing
            # uses the latest trade price. Fit the final exchange-precision
            # quantity to both existing caps instead of discarding a valid
            # signal when that small price difference crosses a cap boundary.
            fee_rate = Decimal("0.001") if recovery_candidate else Decimal("0")
            if wide_candidate:
                fee_rate = Decimal(str(wide_swings.FEE))
                close = indicators["close"]
                if abs(float(best_ask)/close-1)*10000 > self.config.max_signal_fill_divergence_bps:
                    return block_entry("Wide Swings ask moved too far from the signal close")
            # Use the smaller basis for both preflight and fill validation.
            # Existing positions still count toward managed equity and exposure.
            risk_cap = (
                min(Decimal(str(entry_equity)), Decimal(str(usdt_balance)))
                * Decimal(str(self.config.risk.max_risk_per_trade))
                / Decimal(100) * Decimal(str(risk_multiplier))
            )
            exposure_cap = Decimal(str(entry_equity)) * Decimal(str(self.config.risk.position_size_pct)) / Decimal(100)
            if wide_candidate:
                invested = sum(pos.amount*self.exchange.get_current_price(pair)
                               for pair,pos in self.risk_manager.open_positions.items())
                entry_equity = min(entry_equity,usdt_balance+invested)
                budget = wide_swings.exposure_budget(self.risk_manager,entry_equity,invested,indicators["wide_market"])
                exposure_cap = min(exposure_cap,Decimal(str(budget)))
                if exposure_cap <= 0:
                    return block_entry("Wide Swings portfolio limit reached")
            risk_per_unit = abs(Decimal(str(current_price)) - Decimal(str(stop_loss_price))) + Decimal(str(current_price)) * fee_rate
            if risk_per_unit <= 0 or risk_cap <= 0 or exposure_cap <= 0:
                logger.info("Entry blocked for %s: configured risk or exposure budget is unavailable", symbol)
                return block_entry("Configured risk or position-size limit is invalid.")
            if is_manual_operator and custom_quote_amount is not None:
                manual_cash_cap = min(
                    Decimal(str(usdt_balance)) * MAX_MANUAL_BUY_CASH_FRACTION,
                    exposure_cap,
                    Decimal(str(custom_quote_amount)),
                )
                amount_cap = min(amount, exposure_cap / best_ask, manual_cash_cap / best_ask)
            else:
                amount_cap = min(amount, risk_cap / risk_per_unit, exposure_cap / best_ask)
            if amount_cap < amount:
                adjusted_amount = Decimal(str(self.exchange.amount_to_precision(symbol, amount_cap)))
                if not adjusted_amount.is_finite() or adjusted_amount <= 0 or adjusted_amount > amount_cap:
                    logger.warning("Entry blocked for %s: exchange precision could not safely fit the risk budget", symbol)
                    return block_entry("Exchange quantity precision cannot fit this amount under the position limit.")
                logger.info(
                    "Entry size for %s reduced to fit configured risk and exposure limits (%s → %s)",
                    symbol, amount, adjusted_amount,
                )
                amount = adjusted_amount
            needed_quote = amount * best_ask
            asks = book["asks"]
            available = Decimal("0")
            for price, quantity in asks:
                level_price, level_quantity = Decimal(str(price)), Decimal(str(quantity))
                if not level_price.is_finite() or not level_quantity.is_finite() or level_price <= 0 or level_quantity < 0:
                    raise ValueError("Invalid order-book depth")
                if level_price <= best_ask * (1 + Decimal(str(self.config.max_slippage_bps)) / Decimal(10000)):
                    available += level_quantity
            if available < amount:
                logger.info("Entry blocked for %s: insufficient visible depth within slippage limit", symbol)
                return block_entry("Order book depth is too low within the allowed slippage limit.")
            minimum = Decimal(str(limits.get("min_amount") or 0))
            max_amount = limits.get("max_amount")
            min_cost = Decimal(str(limits.get("min_cost") or 0))
            max_cost = limits.get("max_cost")
            if not limits.get("active", True) or amount <= 0 or amount < minimum or (max_amount and amount > Decimal(str(max_amount))) or needed_quote < min_cost or (max_cost and needed_quote > Decimal(str(max_cost))):
                logger.info("Entry blocked for %s by exchange market limits", symbol)
                if needed_quote < min_cost:
                    return block_entry(f"Order is below Binance Demo's minimum value of {min_cost} USDT.")
                if amount < minimum:
                    return block_entry(f"Order quantity is below Binance Demo's minimum of {minimum} {symbol.split('/')[0]}.")
                if max_cost and needed_quote > Decimal(str(max_cost)):
                    return block_entry(f"Order exceeds Binance Demo's maximum value of {max_cost} USDT.")
                return block_entry("Binance Demo has disabled this market or rejected its quantity limits.")
            rounded_risk = amount * abs(Decimal(str(current_price)) - Decimal(str(stop_loss_price)))
            # The experimental recovery route must enforce its reduced cap
            # before submission as well as after the exchange fill. Include
            # estimated entry commission so quantity rounding cannot consume
            # the entire stop-risk budget before the order is placed.
            fee_reserve = amount * Decimal(str(current_price)) * fee_rate
            if rounded_risk + fee_reserve > risk_cap or needed_quote > exposure_cap:
                if is_manual_operator and custom_quote_amount is not None and needed_quote <= exposure_cap:
                    # Custom sizing bypasses only the bot's per-trade size; the
                    # configured per-position notional cap remains mandatory.
                    pass
                else:
                    logger.warning("Rounded amount exceeds configured risk or exposure cap for %s", symbol)
                    return block_entry("The rounded order exceeds the configured risk or position-size limit.")
        except Exception as exc:
            logger.warning("Entry blocked for %s because preflight failed (%s)", symbol, type(exc).__name__)
            return block_entry(manual_order_error_message(exc, stage="Order pre-check"))

        if wide_candidate and int(time.time()*1000)-indicators["candle_ms"]-wide_swings.HOUR > wide_swings.ENTRY_WINDOW:
            return block_entry("Wide Swings signal expired during execution checks")
        # Check minimum order
        cost = amount * Decimal(str(current_price))

        logger.info(
            f"🚀 Executing BUY: {amount:.6f} {symbol} @ ~${current_price:,.2f} "
            f"(${cost:,.2f}) | Confidence: {signal.confidence:.0%}"
        )

        try:
            if getattr(self.config, "post_only_entries", False):
                order, client_order_id = self._post_only_limit_chase_buy(symbol, amount, decision_key)
            else:
                order, client_order_id = self._submit_market_order(symbol, "buy", amount, decision_key)
        except Exception as exc:
            self.risk_manager.halt(f"Buy order state requires reconciliation for {symbol}")
            logger.error("Buy order state requires reconciliation for %s: %s", symbol, exc)
            return block_manual(manual_order_error_message(exc, stage="Order submission"))
        if not order:
            self.risk_manager.store.mark_order_applied(client_order_id)
            return block_manual("Binance Demo returned no order details; verify Orders and balances before retrying.")
        if order:
            raw_fill_status = str(order.get("status", "")).lower()
            filled_quantity = Decimal(str(order.get("filled") or 0))
            requested_quantity = Decimal(str(amount))
            partial_terminal_fill = (
                raw_fill_status in {"closed", "canceled", "rejected", "expired"} and
                filled_quantity > 0 and filled_quantity < requested_quantity * Decimal("0.99999999")
            )
            if not self._confirmed_full_fill(order, amount) and not partial_terminal_fill:
                if self._terminal_zero_fill(order):
                    self.risk_manager.store.mark_order_applied(client_order_id)
                    self.risk_manager.store.append_event("entry_order_no_fill", {
                        "symbol": symbol, "order_id": str(order.get("id", "")),
                        "status": raw_fill_status,
                    })
                    logger.info("Entry order for %s ended without a fill; no position was opened", symbol)
                    return block_manual(f"Binance Demo order ended {raw_fill_status} with zero fill.")
                self.risk_manager.halt(f"Unconfirmed or partial buy fill for {symbol}; reconcile exchange orders and balances")
                logger.error("Buy order for %s was not confirmed fully filled; new orders halted", symbol)
                return block_manual("Order fill is incomplete or unconfirmed. Reconcile Orders before retrying.")
            fill_price = float(order.get("average") or order.get("price") or 0)
            net_filled, base_fee_verified = self._resolve_net_base_filled(order, symbol)
            if net_filled is None and order.get("id"):
                try:
                    refetched = self.exchange.exchange.fetch_order(order.get("id"), symbol)
                    if isinstance(refetched, dict):
                        order = refetched
                        net_filled, base_fee_verified = self._resolve_net_base_filled(order, symbol)
                except Exception:
                    pass
            if net_filled is None:
                # Do not assume that gross execution quantity is sellable:
                # Binance can deduct commission from the received base asset,
                # making a stop for the gross amount fail with insufficient
                # balance and leaving the position unprotected.
                self.risk_manager.halt(
                    f"Buy fill quantity could not be reconciled for {symbol}; operator action required"
                )
                self.risk_manager.store.append_event("unreconciled_buy_fill", {
                    "symbol": symbol,
                    "order_id": str(order.get("id", "")),
                    "filled": str(filled_quantity),
                    "reason": "net_base_quantity_unavailable",
                })
                logger.critical("Could not verify sellable base quantity after buy for %s; position requires operator reconciliation", symbol)
                return block_manual("Order filled, but Binance Demo's sellable quantity could not be confirmed. Reconcile before retrying.")
            fee_ambiguous = not base_fee_verified
            if fee_ambiguous:
                self.risk_manager.store.append_event("buy_fee_missing_reconciled", {
                    "symbol": symbol, "order_id": str(order.get("id", "")),
                    "filled": str(filled_quantity), "tracked_net_amount": str(net_filled),
                    "quantity_source": "account_balance_delta",
                })

            fill_amount = float(net_filled)
            if fill_price <= 0 or fill_amount <= 0:
                self.risk_manager.halt(f"Invalid buy fill details for {symbol}; reconcile exchange orders and balances")
                return block_manual("Order filled, but Binance Demo returned an invalid fill quantity or price. Reconcile before retrying.")

            entry_fee_quote = self._resolve_fee_quote_cost(order, symbol, fill_price)
            if entry_fee_quote is None:
                fee_ambiguous = True
                entry_fee_quote = 0.0

            strategy_stop_adjusted_after_fill = False
            actual_stop_loss = stop_loss_price
            actual_take_profit = None
            if wide_candidate:
                actual_stop_loss = wide_swings.stop_price(fill_price,atr)
                actual_take_profit = wide_swings.target_price(fill_price,actual_stop_loss)
            elif managed_candidate:
                proposed_stop = max(float(swing_low), fill_price * 0.96)
                if not math.isfinite(proposed_stop) or proposed_stop <= 0:
                    self.risk_manager.halt(f"Candidate stop became invalid after fill for {symbol}; manual reconciliation required")
                    return block_manual("Order filled, but the protective stop price is invalid. Reconcile the open position now.")
                if proposed_stop >= fill_price:
                    # A fast gap can invalidate the swing reference after a
                    # market buy. Protect the acquired testnet inventory with
                    # a 4% fallback, then halt for explicit review.
                    actual_stop_loss = fill_price * 0.96
                    strategy_stop_adjusted_after_fill = True
                else:
                    actual_stop_loss = proposed_stop
                target_atr_multiple = 2.0 if recovery_candidate else float(
                    getattr(self.config.strategy, "ema72_take_profit_atr_multiple", 100.0)
                )
                actual_take_profit = fill_price + target_atr_multiple * float(atr)
                if not math.isfinite(actual_take_profit) or actual_take_profit <= fill_price:
                    self.risk_manager.halt(f"Candidate target became invalid after fill for {symbol}; manual reconciliation required")
                    return block_manual("Order filled, but its target price is invalid. Reconcile the open position now.")

            manual_no_stop = bool(
                indicators.get("manual_operator") is True
                and indicators.get("use_stop_loss") is False
            )
            manual_use_take_profit = not (
                indicators.get("manual_operator") is True
                and indicators.get("use_take_profit") is False
            )
            try:
                self.risk_manager.open_position(
                    symbol=symbol,
                    entry_price=fill_price,
                    amount=fill_amount,
                    order_id=order.get("id", ""),
                    atr=atr,
                    entry_fee_quote=entry_fee_quote,
                    stop_loss_override=actual_stop_loss if managed_candidate else None,
                    take_profit_override=actual_take_profit if managed_candidate else None,
                    exit_policy=("wide_swings" if wide_candidate
                                 else "downtrend_rsi_recovery" if recovery_candidate
                                 else "ema72_signal" if ema72_candidate
                                 else "ema36_signal" if pullback_candidate
                                 else "risk_managed"),
                    route=str(indicators.get("route", "") or ""),
                    regime=str(indicators.get("regime", "") or ""),
                    simulated=self._simulated_wallet_active(),
                    stop_policy="operator_no_stop" if manual_no_stop else "exchange",
                    use_take_profit=manual_use_take_profit,
                )
            except Exception as exc:
                logger.error("Failed to open local position: %s", exc)

            position = self.risk_manager.open_positions.get(symbol)
            if position and fee_ambiguous:
                self.risk_manager.mark_position_accounting_incomplete(symbol)
                position = self.risk_manager.open_positions.get(symbol)
            actual_stop_risk = None
            actual_risk_cap = risk_cap
            risk_within_cap = False
            if position:
                actual_stop_risk, risk_within_cap = self._post_fill_stop_risk(
                    fill_amount, fill_price, position.stop_loss_price, entry_fee_quote, float(actual_risk_cap)
                )
            if not position or actual_stop_risk is None:
                self.risk_manager.halt(f"Post-fill risk could not be validated for {symbol}; reconcile position and stop")

            # If the operator explicitly selected no stop for a manual Demo
            # entry, preserve that policy. Every automated or stop-enabled
            # position still requires a confirmed exchange-native stop.
            stop_placed = False
            persistence_failed = (
                self.risk_manager._halt_reason
                == "Open-position state could not be saved; operator reconciliation required"
            )
            if manual_no_stop and position and not persistence_failed:
                self.risk_manager.store.append_event("manual_stop_loss_disabled", {
                    "symbol": symbol, "order_id": str(order.get("id", "")),
                    "entry_price": fill_price, "amount": fill_amount,
                    "stop_policy": "operator_no_stop",
                })
            else:
                # If the position failed local persistence, still place an
                # exchange stop as a contingency for an untracked fill. This
                # rare recovery overrides the no-stop preference because an
                # untracked asset balance cannot be managed safely after restart.
                if manual_no_stop and position and persistence_failed:
                    position.stop_policy = "exchange"
                    self.risk_manager._save_positions()
                    self.risk_manager.store.append_event("manual_no_stop_overridden_for_state_recovery", {
                        "symbol": symbol, "order_id": str(order.get("id", "")),
                        "reason": "position_state_persistence_failed",
                    })
                stop_placed = self._place_and_persist_native_stop(
                    symbol, order.get("id", ""), fallback_sl=actual_stop_loss,
                    fallback_amount=fill_amount, force=manual_no_stop and persistence_failed
                )

            stop_requirement_met = stop_placed or (manual_no_stop and position is not None)
            if self.risk_manager._is_halted or not stop_requirement_met:
                logger.error("Position or stop persistence issue after buy for %s; stop_placed: %s; trading halted", symbol, stop_placed)
                self.risk_manager.store.append_event("unpersisted_entry_incident", {
                    "symbol": symbol, "fill_amount": fill_amount, "fill_price": fill_price,
                    "stop_placed": stop_placed, "stop_policy": "operator_no_stop" if manual_no_stop else "exchange",
                    "order_id": str(order.get("id", ""))
                })
                return block_manual("Order filled, but position or protective-stop persistence failed. Reconcile the open position now.")

            # If the exchange filled far from the closed-candle price that
            # generated this signal, the signal was likely stale or the market
            # gapped. The position is already protected by its stop; record the
            # divergence and halt for review so a non-representative fill is
            # never silently counted as forward evidence.
            signal_close = None
            try:
                candidate_close = float(indicators.get("close"))
                if math.isfinite(candidate_close) and candidate_close > 0:
                    signal_close = candidate_close
            except (TypeError, ValueError):
                signal_close = None
            if managed_candidate and signal_close is not None:
                divergence_bps = abs(fill_price - signal_close) / signal_close * 10000.0
                if divergence_bps > self.config.max_signal_fill_divergence_bps:
                    self.risk_manager.store.append_event("signal_fill_divergence", {
                        "symbol": symbol,
                        "signal_close": str(signal_close),
                        "fill_price": str(fill_price),
                        "divergence_bps": round(divergence_bps, 2),
                        "protective_stop_placed": True,
                    })
                    self.risk_manager.halt(
                        f"Entry for {symbol} filled {divergence_bps:.1f} bps from its signal close; "
                        f"position protected, review required"
                    )
                    return block_manual("Order filled far from the signal price; position is protected and needs review.")

            if not risk_within_cap:
                if is_manual_operator and custom_quote_amount is not None and position is not None:
                    notional = Decimal(str(position.entry_price)) * Decimal(str(position.amount))
                    manual_exposure_cap = Decimal(str(entry_equity)) * Decimal(str(self.config.risk.position_size_pct)) / Decimal(100)
                    risk_within_cap = notional <= manual_exposure_cap
                    if risk_within_cap:
                        self.risk_manager.store.append_event("manual_custom_size_used", {
                            "symbol": symbol,
                            "requested_quote_amount": str(custom_quote_amount),
                            "filled_notional": str(notional),
                            "estimated_stop_risk": str(actual_stop_risk),
                            "bot_risk_budget": str(actual_risk_cap),
                            "risk_budget_overridden": actual_stop_risk > actual_risk_cap,
                        })
            if not risk_within_cap:
                has_exchange_stop = bool(position and position.stop_order_id)
                protection_status = "position protected by a confirmed exchange stop" if has_exchange_stop else "no stop loss is active, as selected"
                self.risk_manager.store.append_event("post_fill_risk_cap_breach", {
                    "symbol": symbol,
                    "estimated_stop_risk_quote": str(actual_stop_risk) if actual_stop_risk is not None else None,
                    "risk_cap_quote": str(actual_risk_cap),
                    "protective_stop_placed": has_exchange_stop,
                })
                self.risk_manager.halt(f"Post-fill stop-risk estimate exceeded its cap for {symbol}; {protection_status}; operator review required")
                logger.critical("Post-fill stop risk for %s exceeded the configured cap; entries halted", symbol)
                return block_manual("Order filled, but post-fill risk validation failed. Check the stop and review the position.")

            if fee_ambiguous:
                protection_status = "position protected by a confirmed exchange stop" if position and position.stop_order_id else "no stop loss is active, as selected"
                self.risk_manager.halt(f"Buy fee details were incomplete for {symbol}; {protection_status}; operator reconciliation required")
                return block_manual("Order filled, but its fee could not be confirmed. Reconcile the fill before another order.")

            if strategy_stop_adjusted_after_fill:
                self.risk_manager.store.append_event("strategy_stop_adjusted_after_fill", {
                    "symbol": symbol,
                    "strategy": candidate_strategy,
                    "fill_price": fill_price,
                    "fallback_stop_price": actual_stop_loss,
                    "swing_low_reference": swing_low,
                    "protective_stop_placed": True,
                })
                self.risk_manager.halt(
                    f"Market fill invalidated the candidate swing stop for {symbol}; 4% fallback protected position, operator review required"
                )
                return

            self.risk_manager.store.mark_order_applied(client_order_id)
            if partial_terminal_fill:
                routine_partial = bool(self._verified_demo_mode() and stop_placed and position.accounting_complete
                                       and base_fee_verified and position.order_id)
                if routine_partial:
                    routine_partial = bool(self._reconcile_exchange_state(require_protective_stop_for=symbol)
                                           and not self.risk_manager._is_halted)
                if not routine_partial and not self.risk_manager._is_halted:
                    self.risk_manager.halt(f"Partial entry fill for {symbol} was protected; manual review required")
                self.risk_manager.store.append_event("partial_entry_fill", {
                    "symbol": symbol, "order_id": str(order.get("id", "")),
                    "requested": str(requested_quantity), "filled": str(filled_quantity),
                    "protected_amount": str(net_filled),
                    "routine_reconciliation": routine_partial,
                })

            pos = self.risk_manager.open_positions.get(symbol)
            sl_text = (
                "None (operator chose no stop)"
                if pos and pos.stop_policy == "operator_no_stop"
                else f"${pos.stop_loss_price:,.2f}" if pos else "N/A"
            )
            tp_text = (
                f"${pos.take_profit_price:,.2f} (100×ATR backstop)" if pos and pos.exit_policy in {"ema72_signal", "ema36_signal"} and pos.take_profit_price is not None
                else "EMA72 completed-candle exit" if pos and pos.exit_policy == "ema72_signal"
                else "EMA36 completed-candle exit" if pos and pos.exit_policy == "ema36_signal"
                else f"${pos.take_profit_price:,.2f} (2×ATR target)" if pos and pos.exit_policy == "downtrend_rsi_recovery" and pos.take_profit_price is not None
                else f"${pos.take_profit_price:,.2f}" if pos and pos.take_profit_price is not None
                else "N/A"
            )

            msg = (
                f"🟢 *BOT BUY EXECUTED*\n"
                f"Pair: `{symbol}`\n"
                + ("Entry Type: Manual Demo\n" if indicators.get("manual_operator") is True else "")
                + f"Amount: `{fill_amount:.6f}`\n"
                + f"Entry Price: `${fill_price:,.2f}`\n"
                + f"Stop Loss: `{sl_text}`\n"
                + f"Take Profit: `{tp_text}`\n"
                + f"Reason: {signal.reason}"
            )
            self.send_notification(msg, subject=f"🟢 Bot BUY: {symbol} @ ${fill_price:,.2f}")

            self._log_trade({
                "action": "BUY",
                "symbol": symbol,
                "price": fill_price,
                "amount": fill_amount,
                "cost": fill_price * fill_amount,
                "confidence": signal.confidence,
                "reason": signal.reason,
                "indicators": signal.indicators,
            })

    def _handle_sell_signal(self, signal, decision_key="manual"):
        """Process a SELL signal — sell if we have an open position."""
        symbol = signal.symbol

        if symbol not in self.risk_manager.open_positions:
            logger.debug(f"SELL signal for {symbol} but no open position — ignoring")
            return

        current_price = self.exchange.get_current_price(symbol)
        if current_price is None or current_price <= 0:
            return

        position = self.risk_manager.open_positions[symbol]
        is_manual_operator_exit = bool(
            isinstance(getattr(signal, "indicators", None), dict)
            and signal.indicators.get("manual_operator") is True
        )
        if getattr(position, "route", "") == "manual_operator" and not is_manual_operator_exit:
            logger.info("Strategy SELL for %s ignored: operator-managed Demo position; protective exits remain active", symbol)
            return
        old_stop_price = position.stop_loss_price
        position_amount = position.amount

        if not self._cancel_exchange_stop(symbol):
            return

        logger.info(
            f"🔻 Executing SELL: {position_amount:.6f} {symbol} @ ~${current_price:,.2f} "
            f"| Confidence: {signal.confidence:.0%}"
        )

        try:
            order, client_order_id = self._submit_market_order(symbol, "sell", position_amount, decision_key)
        except Exception as exc:
            safe_to_reprotect = self._sell_was_not_submitted(symbol, decision_key)
            restored = safe_to_reprotect and self._place_and_persist_native_stop(
                symbol, f"reprotect_{int(time.time()*1000)}",
                fallback_sl=old_stop_price, fallback_amount=position_amount,
            )
            self.risk_manager.halt(
                f"Sell order state requires reconciliation for {symbol}; "
                + (self._exit_protection_status(position, restored) if position.stop_policy == "operator_no_stop" or restored
                   else "do not duplicate an uncertain sell; operator reconciliation required")
            )
            logger.error("Sell order state requires reconciliation for %s (%s)", symbol, type(exc).__name__)
            return
        if not order:
            restored = self._place_and_persist_native_stop(
                symbol, f"reprotect_{int(time.time()*1000)}",
                fallback_sl=old_stop_price, fallback_amount=position_amount,
            )
            self.risk_manager.halt(
                f"Sell order was rejected for {symbol}; "
                f"{self._exit_protection_status(position, restored)}; operator action required"
            )
            return
        if order:
            if not self._confirmed_full_fill(order, position_amount):
                if self._recover_terminal_partial_sell(symbol, order, client_order_id, position_amount):
                    return
                if str(order.get("status", "")).lower() not in {"closed", "canceled", "rejected", "expired"}:
                    self.risk_manager.halt(
                        f"Sell order for {symbol} remains open or uncertain; trading halted until the order is reconciled. "
                        f"{self._exit_protection_status(position, False)}."
                    )
                    return
                if not self._terminal_zero_fill(order):
                    self.risk_manager.halt(
                        f"Partial sell for {symbol} could not be reconciled; protective order was not duplicated. "
                        f"{self._exit_protection_status(position, False)}."
                    )
                    return
                self.risk_manager.store.mark_order_applied(client_order_id)
                restored = self._place_and_persist_native_stop(symbol, f"reprotect_{int(time.time()*1000)}", fallback_sl=old_stop_price, fallback_amount=position_amount)
                self.risk_manager.halt(f"Unconfirmed or partial sell fill for {symbol}; {self._exit_protection_status(position, restored)}, reconcile exchange orders and balances")
                logger.error("Sell order for %s was not confirmed fully filled", symbol)
                return
            fill_price = float(order.get("average") or order.get("price") or 0)
            if fill_price <= 0:
                restored = self._place_and_persist_native_stop(symbol, f"reprotect_{int(time.time()*1000)}", fallback_sl=old_stop_price, fallback_amount=position_amount)
                self.risk_manager.halt(f"Invalid sell fill details for {symbol}; {self._exit_protection_status(position, restored)}, reconcile exchange orders and balances")
                return

            fee_cost = self._resolve_fee_quote_cost(order, symbol, fill_price)

            record = self.risk_manager.close_position(
                symbol=symbol,
                exit_price=fill_price,
                reason=(f"Manual Demo exit: {signal.reason}" if is_manual_operator_exit
                        else f"Strategy signal: {signal.reason}"),
                fee_cost=fee_cost
            )

            if record:
                self._log_closed_trade(record, record.reason, fill_price, str(order.get("id", "")))
                # The terminal order is not fully applied until its close row
                # is durable. If ledger persistence fails, leave the intent
                # unresolved so the next account check cannot silently resume.
                self.risk_manager.store.mark_order_applied(client_order_id)
                pnl_text = (
                    f"${record.pnl:+,.2f} ({record.pnl_pct:+.2f}%)"
                    if record.accounting_complete else "pending fee/partial-fill reconciliation"
                )
                msg = (
                    f"🔴 *BOT SELL EXECUTED*\n"
                    f"Pair: `{symbol}`\n"
                    + ("Entry Type: Manual Demo exit\n" if is_manual_operator_exit else "")
                    + f"Exit Price: `${fill_price:,.2f}`\n"
                    + f"P&L: {pnl_text}\n"
                    + f"Reason: {record.reason}"
                )
                subject_pnl = f"${record.pnl:+,.2f}" if record.accounting_complete else "pending reconciliation"
                self.send_notification(msg, subject=f"🔴 Bot SELL: {symbol} (P&L: {subject_pnl})")

    def manual_demo_buy(
        self, symbol: str, request_id: str, use_stop_loss: bool = True,
        require_bot_buy_signal: bool = False, custom_quote_amount: float | None = None,
        use_take_profit: bool = True, allow_correlated_manual: bool = False,
    ) -> dict:
        """Open one operator-requested Demo position through normal risk and fill handling."""
        allowed_symbols = {pair.strip() for pair in self.config.strategy.trading_pairs}
        if not (self.config.exchange.paper_trading
                and self.config.exchange.paper_environment == "demo"):
            return {"success": False, "message": "Manual buys are available only on Binance Demo. No order was sent."}
        if getattr(self.exchange, "is_fallback_simulated", False):
            return {"success": False, "message": "Authenticated Binance Demo is unavailable. No order was sent."}
        if symbol not in allowed_symbols:
            return {"success": False, "message": "Choose a market configured for this bot."}
        if not isinstance(request_id, str) or not re.fullmatch(r"[a-fA-F0-9]{32}", request_id):
            return {"success": False, "message": "The trade request could not be validated. Refresh and try again."}
        if not isinstance(use_stop_loss, bool):
            return {"success": False, "message": "Choose whether this Demo position should use a stop loss."}
        if not isinstance(use_take_profit, bool):
            return {"success": False, "message": "Choose whether this Demo position should use a take-profit target."}
        if not isinstance(require_bot_buy_signal, bool):
            return {"success": False, "message": "Choose whether the active strategy must confirm a BUY."}
        if not isinstance(allow_correlated_manual, bool):
            return {"success": False, "message": "Confirm correlated exposure for this Demo buy."}
        if custom_quote_amount is not None:
            try:
                custom_quote_amount = Decimal(str(custom_quote_amount))
            except (InvalidOperation, TypeError, ValueError):
                return {"success": False, "message": "Enter a valid spend amount in USDT."}
            if not custom_quote_amount.is_finite() or custom_quote_amount <= 0:
                return {"success": False, "message": "Enter a spend amount greater than zero."}
        if not self._cycle_lock.acquire(timeout=10):
            return {"success": False, "message": "Order blocked: account check is busy. Wait briefly and retry."}
        try:
            risk = self.risk_manager
            if risk.entry_mode() != "ACTIVE" or risk._is_halted:
                return {"success": False, "message": f"Order blocked by safety control: {risk._halt_reason or 'entries are paused'}. No order was sent."}
            if risk.route_halts():
                return {"success": False, "message": "Order blocked: a strategy loss pause is active."}
            position_limit = int(risk.config.max_open_positions)
            if len(risk.open_positions) >= position_limit:
                return {"success": False, "message": f"Position limit reached ({position_limit}). No order was sent."}
            if symbol in risk.open_positions:
                return {"success": False, "message": f"Order blocked: {symbol} already has an open position."}
            if not self._reconcile_exchange_state():
                detail = self._last_account_error or risk._halt_reason or "Refresh the account check."
                return {"success": False, "message": f"Order blocked: account reconciliation failed. {detail}"}
            if not self._last_reconciliation_ok or risk.store.unresolved_orders():
                unresolved = risk.store.unresolved_orders()
                detail = unresolved[0].get("symbol") if unresolved and isinstance(unresolved[0], dict) else None
                market_detail = f" for {detail}" if detail else ""
                return {"success": False, "message": f"Order blocked: unresolved order state{market_detail}. Reconcile it before retrying."}
            if custom_quote_amount is not None:
                try:
                    available_cash = Decimal(str(self.exchange.get_usdt_balance()))
                    managed_equity = self._bot_managed_equity()
                    position_cap = managed_equity * Decimal(str(risk.config.position_size_pct)) / Decimal(100)
                    max_custom_quote = min(available_cash * MAX_MANUAL_BUY_CASH_FRACTION, position_cap)
                except Exception as exc:
                    return {"success": False, "message": manual_order_error_message(exc, stage="Custom-size account check")}
                if not all(value.is_finite() for value in (available_cash, managed_equity, max_custom_quote)) or max_custom_quote <= 0:
                    return {"success": False, "message": "Order blocked: available balance or position limit could not be verified."}
                if custom_quote_amount > max_custom_quote:
                    return {"success": False, "message": f"Amount exceeds the Demo limit. Maximum for this order: {max_custom_quote:.2f} USDT."}
            if require_bot_buy_signal:
                latest = self.last_signals.get(symbol)
                timeframe_seconds = {"15m": 900, "30m": 1800, "1h": 3600, "4h": 14400, "1d": 86400}.get(
                    str(getattr(self.config.strategy, "timeframe", ""))
                )
                try:
                    analyzed_at = datetime.fromisoformat(str(latest.get("timestamp", "")).replace("Z", "+00:00"))
                    signal_age = (datetime.now(timezone.utc) - analyzed_at.astimezone(timezone.utc)).total_seconds()
                except (AttributeError, TypeError, ValueError):
                    latest, signal_age = None, float("inf")
                max_signal_age = timeframe_seconds + (2 * getattr(self, "_worker_interval_seconds", 60)) if timeframe_seconds else 0
                if not latest or not timeframe_seconds or signal_age < -60 or signal_age > max_signal_age:
                    return {"success": False, "message": "The bot has no fresh strategy check for this market. No order was sent; wait for the next completed-candle check."}
                if str(latest.get("signal", "")).upper() != "BUY":
                    current_signal = str(latest.get("signal", "unknown")).upper()
                    return {"success": False, "message": f"The active strategy currently says {current_signal}, not BUY. No order was sent."}
            decision_key = f"dashboard-manual-buy:{request_id.lower()}"
            client_id = self._client_order_id(symbol, "buy", decision_key)
            if risk.store.get_order(client_id):
                return {"success": False, "message": "This request was already recorded. Check Positions and Logs before trying again."}

            signal = TradeSignal(
                Signal.BUY, symbol, 1.0,
                "Manual Demo entry requested by operator",
                {"manual_operator": True, "strategy": "manual_demo", "route": "manual_operator",
                 "use_stop_loss": use_stop_loss, "require_bot_buy_signal": require_bot_buy_signal,
                 "use_take_profit": use_take_profit,
                 "allow_correlated_manual": allow_correlated_manual,
                 "manual_custom_quote_amount": str(custom_quote_amount) if custom_quote_amount is not None else None},
            )
            self._handle_buy_signal(signal, decision_key=decision_key)
            position = risk.open_positions.get(symbol)
            if not position:
                correlation_confirmation_required = bool(
                    signal.indicators.get("manual_correlation_confirmation_required")
                )
                return {
                    "success": False,
                    "requires_correlated_confirmation": correlation_confirmation_required,
                    "message": signal.indicators.get("manual_block_reason") or risk._halt_reason or "Order blocked: a risk or execution check failed. Open Logs for the failed check.",
                }
            details = {
                "symbol": symbol,
                "entry_price": position.entry_price,
                "amount": position.amount,
                "stop_loss_price": position.stop_loss_price,
                "stop_policy": position.stop_policy,
                "take_profit_price": position.take_profit_price,
                "use_take_profit": position.take_profit_price is not None,
                "stop_protected": bool(position.stop_order_id),
                "accounting_complete": bool(position.accounting_complete),
                "manual_operator": True,
                "bot_buy_signal_required": require_bot_buy_signal,
                "requested_quote_amount": float(custom_quote_amount) if custom_quote_amount is not None else None,
                "filled_quote_amount": round(position.entry_price * position.amount + position.entry_fee_quote, 2),
                "correlated_exposure_override": bool(signal.indicators.get("correlated_exposure_override_applied")),
            }
            try:
                risk.store.append_event("manual_demo_buy_completed", details)
            except Exception:
                logger.exception("Manual Demo buy completed but its audit event could not be saved for %s", symbol)
            if position.stop_policy == "operator_no_stop":
                amount_text = (
                    f" Tracked value about {details['filled_quote_amount']:.2f} USDT."
                    if custom_quote_amount is not None else ""
                )
                message = f"Demo buy filled: {symbol}, {position.amount:.8g} received.{amount_text} Stop is off; no stop loss is active. Monitor it yourself."
                if not position.accounting_complete:
                    message += " Fees need review; new orders are paused."
                if risk._is_halted:
                    message += f" Safety pause: {risk._halt_reason or 'operator review required'}."
            elif not position.stop_order_id:
                message = f"Demo buy filled: {symbol}. Exchange stop was not confirmed; new orders are halted. Do not retry."
            elif risk._is_halted:
                message = f"Demo buy filled for {symbol}; safety pause: {risk._halt_reason}. No more orders until reviewed."
            elif not position.accounting_complete:
                message = f"Demo buy filled for {symbol}; fee accounting is incomplete. New orders are paused for reconciliation."
            else:
                message = f"Demo buy filled: {symbol} near {position.entry_price:.8g}. Exchange stop confirmed; bot strategy exits do not manage this manual position."
            if position.take_profit_price is None:
                message += " Take-profit is off; monitor the position and close it manually."
            else:
                message += f" Take-profit at {position.take_profit_price:.8g} is app-monitored; it is not an exchange order."
            if details["correlated_exposure_override"]:
                message += " Correlated exposure accepted for this Demo buy only."
            return {
                "success": True,
                **details,
                "safety_halt": bool(risk._is_halted),
                "message": message,
            }
        except Exception as exc:
            logger.exception("Manual Demo buy failed for %s", symbol)
            return {"success": False, "message": manual_order_error_message(exc, stage="Manual Demo buy")}
        finally:
            self._cycle_lock.release()

    def check_stop_loss_take_profit(self):
        """Check all open positions for Trailing SL, Breakeven, and TP triggers."""
        # 1. Sync any tightened break-even or trailing stops to Binance exchange (F-05)
        for sym, pos in list(self.risk_manager.open_positions.items()):
            if pos.exit_policy in {"ema72_signal", "downtrend_rsi_recovery", "ema36_signal", "wide_swings"}:
                continue
            if pos.stop_policy == "operator_no_stop":
                continue
            cur_p = self.exchange.get_current_price(sym)
            if cur_p is not None and cur_p > 0:
                gain_pct = ((cur_p - pos.entry_price) / pos.entry_price) * 100
                if gain_pct >= 1.5 and not pos.break_even_activated:
                    pos.stop_loss_price = max(pos.stop_loss_price, pos.entry_price)
                    pos.break_even_activated = True
                    if not self.risk_manager._save_positions() or not self._sync_exchange_stop(sym):
                        self.risk_manager.halt(f"Break-even stop update failed for {sym}; manual reconciliation required")
                        return
                elif pos.break_even_activated:
                    trailing_sl = pos.highest_price * (1 - 0.015)
                    if trailing_sl > pos.stop_loss_price:
                        pos.stop_loss_price = trailing_sl
                        if not self.risk_manager._save_positions() or not self._sync_exchange_stop(sym):
                            self.risk_manager.halt(f"Trailing stop update failed for {sym}; manual reconciliation required")
                            return

        to_close = self.risk_manager.check_positions(
            self.exchange.get_current_price
        )

        for symbol, reason in to_close:
            current_price = self.exchange.get_current_price(symbol)
            if current_price is None or current_price <= 0:
                continue
            position = self.risk_manager.open_positions.get(symbol)
            if not position:
                continue

            old_stop_price = position.stop_loss_price
            position_amount = position.amount
            stop_policy_status = "no stop loss is active, as selected" if position.stop_policy == "operator_no_stop" else "protective stop state is uncertain"

            if not self._cancel_exchange_stop(symbol):
                return

            logger.info(f"🔻 Auto-closing {symbol}: {reason}")

            try:
                key = f"stop:{position.order_id}:{reason}:{int(time.time() // 60)}"
                order, client_order_id = self._submit_market_order(symbol, "sell", position_amount, key)
            except Exception as exc:
                safe_to_reprotect = self._sell_was_not_submitted(symbol, key)
                restored = safe_to_reprotect and self._place_and_persist_native_stop(
                    symbol, f"reprotect_{int(time.time()*1000)}",
                    fallback_sl=old_stop_price, fallback_amount=position_amount,
                )
                self.risk_manager.halt(
                    f"Exit order state requires reconciliation for {symbol}; "
                    + (stop_policy_status if position.stop_policy == "operator_no_stop" else
                       "protective stop restored" if restored else "do not duplicate an uncertain sell; operator reconciliation required")
                )
                logger.error("Automatic exit order state requires reconciliation for %s (%s)", symbol, type(exc).__name__)
                return
            if not order:
                restored = self._place_and_persist_native_stop(
                    symbol, f"reprotect_{int(time.time()*1000)}",
                    fallback_sl=old_stop_price, fallback_amount=position_amount,
                )
                self.risk_manager.halt(
                    f"Automatic exit order was rejected for {symbol}; "
                    f"{self._exit_protection_status(position, restored)}; operator action required"
                )
                return
            if order:
                if not self._confirmed_full_fill(order, position_amount):
                    if self._recover_terminal_partial_sell(symbol, order, client_order_id, position_amount):
                        return
                    if str(order.get("status", "")).lower() not in {"closed", "canceled", "rejected", "expired"}:
                        self.risk_manager.halt(
                            f"Automatic exit order for {symbol} remains open or uncertain; trading halted until the order is reconciled. "
                            f"{self._exit_protection_status(position, False)}."
                        )
                        return
                    if not self._terminal_zero_fill(order):
                        self.risk_manager.halt(
                            f"Partial automatic exit for {symbol} could not be reconciled; protective order was not duplicated. "
                            f"{self._exit_protection_status(position, False)}."
                        )
                        return
                    self.risk_manager.store.mark_order_applied(client_order_id)
                    restored = self._place_and_persist_native_stop(symbol, f"reprotect_{int(time.time()*1000)}", fallback_sl=old_stop_price, fallback_amount=position_amount)
                    self.risk_manager.halt(f"Unconfirmed or partial automatic exit for {symbol}; {self._exit_protection_status(position, restored)}; reconcile exchange orders and balances")
                    logger.error("Automatic exit for %s was not confirmed fully filled", symbol)
                    return
                fill_price = float(order.get("average") or order.get("price") or 0)
                if fill_price <= 0:
                    restored = self._place_and_persist_native_stop(symbol, f"reprotect_{int(time.time()*1000)}", fallback_sl=old_stop_price, fallback_amount=position_amount)
                    self.risk_manager.halt(f"Invalid automatic-exit fill details for {symbol}; {self._exit_protection_status(position, restored)}; reconcile exchange orders and balances")
                    return
                fee_cost = self._resolve_fee_quote_cost(order, symbol, fill_price)

                record = self.risk_manager.close_position(symbol, fill_price, reason, fee_cost=fee_cost)

                if record:
                    self._log_closed_trade(record, record.reason, fill_price, str(order.get("id", "")))
                    # Keep the order journal open until the realized trade is
                    # in the durable ledger; reconciliation can then recover
                    # a failed applied-marker write from that ledger row.
                    self.risk_manager.store.mark_order_applied(client_order_id)
                    pnl_text = (
                        f"${record.pnl:+,.2f} ({record.pnl_pct:+.2f}%)"
                        if record.accounting_complete else "pending fee/partial-fill reconciliation"
                    )
                    msg = (
                        f"🛡️ *POSITION CLOSED ({reason})*\n"
                        f"Pair: `{symbol}`\n"
                        f"Exit Price: `${fill_price:,.2f}`\n"
                        f"P&L: {pnl_text}"
                    )
                    self.send_notification(msg, subject=f"🛡️ Position Closed: {symbol} ({reason})")

    def print_status(self):
        """Print current bot status including open positions and P&L."""
        balance = self.exchange.get_usdt_balance()
        positions = self.risk_manager.open_positions
        mode = self._trading_mode_label()

        print(f"\n{'─' * 60}")
        print(f"  Cycle #{self._cycle_count} | "
              f"Mode: {mode} | "
              f"USDT Balance: ${balance:,.2f} | "
              f"Positions: {len(positions)}/{self.config.risk.max_open_positions}")

        if positions:
            for symbol, pos in positions.items():
                current = self.exchange.get_current_price(symbol)
                if current is None or current <= 0:
                    stop_text = "No stop loss (operator-managed)" if getattr(pos, "stop_policy", "exchange") == "operator_no_stop" else f"SL: ${pos.stop_loss_price:,.2f}"
                    target = ("EMA72 close exit" if pos.exit_policy == "ema72_signal"
                              else "EMA36 close exit" if pos.exit_policy == "ema36_signal"
                              else f"${pos.take_profit_price:,.2f} (2×ATR target)" if pos.exit_policy == "downtrend_rsi_recovery"
                              else f"${pos.take_profit_price:,.2f}")
                    print(f"    ⚠️ {symbol}: price unavailable | {stop_text} | TP/exit: {target}")
                    continue
                pnl = pos.unrealized_pnl(current)
                pnl_pct = pos.unrealized_pnl_pct(current)
                emoji = "📈" if pnl >= 0 else "📉"
                be_tag = " [BREAK-EVEN]" if pos.break_even_activated else ""
                target = ("EMA72 close exit" if pos.exit_policy == "ema72_signal"
                          else "EMA36 close exit" if pos.exit_policy == "ema36_signal"
                          else f"${pos.take_profit_price:,.2f} (2×ATR target)" if pos.exit_policy == "downtrend_rsi_recovery" and pos.take_profit_price is not None
                          else "No target · manual close" if pos.take_profit_price is None
                          else f"${pos.take_profit_price:,.2f}")
                print(
                    f"    {emoji} {symbol}: ${pos.entry_price:,.2f} → "
                    f"${current:,.2f} | P&L: ${pnl:+,.2f} ({pnl_pct:+.2f}%){be_tag} | "
                    f"{'No stop loss (operator-managed)' if getattr(pos, 'stop_policy', 'exchange') == 'operator_no_stop' else f'SL: ${pos.stop_loss_price:,.2f}'} | TP/exit: {target}"
                )

        print(f"{'─' * 60}")

    def _trading_mode_label(self) -> str:
        """Describe the exchange mode actually configured for this worker."""
        if not self.config.exchange.paper_trading:
            return "Live trading"
        if getattr(self.exchange, "is_fallback_simulated", False):
            return "Simulated paper fallback"
        environment = str(self.config.exchange.paper_environment).strip().lower()
        return {
            "demo": "Binance Demo",
            "testnet": "Spot Testnet",
            "simulated": "Simulated paper",
        }.get(environment, f"Paper ({environment or 'unknown'})")

    def emergency_stop(self) -> tuple[bool, str]:
        """Pause entries, cancel exchange orders, close tracked spot positions, and latch halt."""
        if not self._cycle_lock.acquire(timeout=30):
            self.risk_manager.set_exit_only()
            self.risk_manager.halt("Emergency stop requested while a trading cycle was still running")
            return False, "Could not acquire the trading lock; entries are paused and the bot is halted."
        try:
            self.risk_manager.set_exit_only()
            try:
                _, open_orders = self.exchange.fetch_account_snapshot()
                bot_cancelled_count = 0
                non_bot_untouched_count = 0
                for order in open_orders:
                    cid = str(order.get("clientOrderId") or "")
                    oid = str(order.get("id") or "")
                    sym = order.get("symbol")
                    is_bot_order = (
                        cid.startswith("cb") or
                        cid.startswith("testnet-smoke") or
                        cid.startswith("sim_") or
                        cid.startswith("client_") or
                        cid.startswith("stop") or
                        self.risk_manager.store.is_known_client_order(cid)
                    )
                    if is_bot_order:
                        if not self.exchange.cancel_order(oid, sym):
                            raise RuntimeError(f"Bot-owned order {oid} ({cid}) could not be cancelled")
                        bot_cancelled_count += 1
                    else:
                        non_bot_untouched_count += 1
                        logger.info("Emergency stop: leaving external/manual order %s (%s) untouched", oid, cid)
            except Exception as exc:
                self.risk_manager.halt("Emergency stop could not verify/cancel exchange orders; operator action required")
                detail = str(exc) if isinstance(exc, AccountAccessError) else f"Exchange-order cancellation failed ({type(exc).__name__})"
                return False, f"Entries paused. {detail} Inspect the Testnet account before attempting recovery."

            for symbol, position in list(self.risk_manager.open_positions.items()):
                safe_to_reprotect = False
                key = f"emergency-stop:{position.order_id}:{datetime.now(timezone.utc).date().isoformat()}"
                try:
                    order, client_id = self._submit_market_order(symbol, "sell", position.amount, key)
                    if not order:
                        safe_to_reprotect = True
                        raise RuntimeError("the exchange explicitly rejected the close order")
                    if not self._confirmed_full_fill(order, position.amount):
                        if self._recover_terminal_partial_sell(symbol, order, client_id, position.amount):
                            remaining_protection = (
                                "the remaining amount has no stop loss, as selected"
                                if getattr(position, "stop_policy", "exchange") == "operator_no_stop"
                                else "the remaining amount was re-protected"
                            )
                            return False, f"Emergency stop reconciled a partial close for {symbol}; {remaining_protection} and trading is halted."
                        if str(order.get("status", "")).lower() not in {"closed", "canceled", "rejected", "expired"}:
                            raise RuntimeError("the sell order remains open or uncertain; reconciliation is required before another sell order")
                        if not self._terminal_zero_fill(order):
                            raise RuntimeError("the terminal partial fill could not be reconciled; manual account review is required")
                        safe_to_reprotect = True
                        self.risk_manager.store.mark_order_applied(client_id)
                        raise RuntimeError("the close order was not fully confirmed")
                    fill_price = float(order.get("average") or order.get("price") or 0)
                    if not math.isfinite(fill_price) or fill_price <= 0:
                        raise RuntimeError("the exchange returned invalid fill details")
                    fee_cost = self._resolve_fee_quote_cost(order, symbol, fill_price)
                    record = self.risk_manager.close_position(
                        symbol, fill_price, "Emergency stop", fee_cost=fee_cost
                    )
                    if not record:
                        raise RuntimeError("closed-position state could not be persisted")
                    self._log_closed_trade(record, record.reason, fill_price, str(order.get("id", "")))
                    self.risk_manager.store.mark_order_applied(client_id)
                except Exception as exc:
                    safe_to_reprotect = safe_to_reprotect or self._sell_was_not_submitted(symbol, key)
                    if safe_to_reprotect:
                        self._place_and_persist_native_stop(
                            symbol, f"reprotect_{int(time.time()*1000)}",
                            fallback_sl=position.stop_loss_price, fallback_amount=position.amount,
                        )
                    self.risk_manager.halt(f"Emergency stop failed to close tracked position {symbol}; operator action required")
                    return False, f"Entries paused. Could not safely confirm the close for {symbol} ({type(exc).__name__})."

            self.risk_manager.halt("Emergency stop complete; manual review required before resuming")
            msg = f"Bot-owned exchange orders ({bot_cancelled_count}) were cancelled and tracked positions were closed. Trading is halted."
            if non_bot_untouched_count > 0:
                msg += f" Note: {non_bot_untouched_count} external/manual order(s) were left untouched."
            return True, msg
        finally:
            self._cycle_lock.release()

    def close_position_manually(self, symbol: str, allow_loss_close: bool = False) -> dict:
        """Market-close one tracked paper position after exchange reconciliation."""
        if not isinstance(allow_loss_close, bool):
            return {"success": False, "message": "Invalid loss-close confirmation."}
        if not self.config.exchange.paper_trading:
            return {"success": False, "message": "Manual dashboard closes are disabled outside paper trading."}
        if getattr(self.exchange, "is_fallback_simulated", False):
            return {"success": False, "message": "The authenticated Demo account is unavailable; no order was sent."}
        if symbol not in {pair.strip() for pair in self.config.strategy.trading_pairs}:
            return {"success": False, "message": "That market is not configured for this bot."}
        if not self._cycle_lock.acquire(timeout=10):
            return {"success": False, "message": "The bot is checking the account. Wait briefly and try again."}
        try:
            if symbol not in self.risk_manager.open_positions:
                return {"success": False, "message": "This position is no longer open."}
            if not self._reconcile_exchange_state():
                return {
                    "success": False,
                    "message": "Account check failed, so the close was not submitted. Review the account status first.",
                }

            position = self.risk_manager.open_positions[symbol]
            try:
                current_price = self.exchange.get_current_price(symbol)
            except Exception:
                logger.warning("Could not fetch a fresh price before manual close for %s", symbol, exc_info=True)
                current_price = None
            estimate_available = (
                isinstance(current_price, (int, float))
                and math.isfinite(float(current_price)) and current_price > 0
                and position.accounting_complete
            )
            estimated_net_pnl = None
            estimated_net_pnl_pct = None
            if estimate_available:
                current_price = float(current_price)
                gross_pnl = (current_price - position.entry_price) * position.amount
                estimated_exit_fee = current_price * position.amount * ESTIMATED_TAKER_FEE_RATE
                estimated_net_pnl = gross_pnl - position.entry_fee_quote - estimated_exit_fee
                cost_basis = position.entry_price * position.amount
                estimated_net_pnl_pct = estimated_net_pnl / cost_basis * 100 if cost_basis > 0 else None
            if (not estimate_available or estimated_net_pnl <= 0) and not allow_loss_close:
                message = (
                    f"Current estimated net result is ${estimated_net_pnl:+,.2f} ({estimated_net_pnl_pct:+.2f}%) after known entry fees and estimated sell fees."
                    if estimate_available and estimated_net_pnl_pct is not None else
                    "A reliable net estimate is unavailable because price or fee accounting is incomplete."
                )
                return {
                    "success": False,
                    "requires_confirmation": True,
                    "estimated_net_pnl": estimated_net_pnl,
                    "estimated_net_pnl_pct": estimated_net_pnl_pct,
                    "message": f"Close not submitted. {message} Review the estimate and explicitly confirm if you still want to close.",
                }

            previous_trade_count = len(self.risk_manager.trade_history)
            decision_key = f"dashboard-manual-close:{int(time.time() * 1000)}"
            signal = TradeSignal(
                Signal.SELL, symbol, 1.0,
                "Manually closed from dashboard", {"manual_operator": True},
            )
            self._handle_sell_signal(signal, decision_key=decision_key)

            if symbol in self.risk_manager.open_positions:
                remaining_position = self.risk_manager.open_positions[symbol]
                exit_state = (
                    "no stop loss is active, as selected; check the exchange order state"
                    if getattr(remaining_position, "stop_policy", "exchange") == "operator_no_stop"
                    else "check its protective stop and exchange order state"
                )
                return {
                    "success": False,
                    "message": self.risk_manager._halt_reason or f"The position remains open; {exit_state}.",
                    "halted": self.risk_manager._is_halted,
                }
            if len(self.risk_manager.trade_history) <= previous_trade_count:
                self.risk_manager.halt("Manual close state could not be verified; operator reconciliation required")
                return {
                    "success": False,
                    "message": "The position state changed, but its close record could not be verified. Review exchange orders before retrying.",
                    "halted": True,
                }

            record = self.risk_manager.trade_history[-1]
            return {
                "success": True,
                "accounting_complete": record.accounting_complete,
                "symbol": record.symbol,
                "exit_price": record.exit_price,
                "pnl": record.pnl,
                "pnl_pct": record.pnl_pct,
                "loss_close_override": allow_loss_close and (not estimate_available or estimated_net_pnl <= 0),
                "message": (
                    f"Closed {symbol} at market. Net result: ${record.pnl:+,.2f} ({record.pnl_pct:+.2f}%)."
                    if record.accounting_complete and record.pnl is not None
                    else f"Closed {symbol}, but final fees or fills need reconciliation. New entries are halted."
                ),
            }
        except Exception as exc:
            logger.exception("Dashboard manual close failed for %s", symbol)
            position = self.risk_manager.open_positions.get(symbol)
            if position and not position.stop_order_id:
                self._place_and_persist_native_stop(
                    symbol, f"manual_close_reprotect_{int(time.time() * 1000)}",
                    fallback_sl=position.stop_loss_price, fallback_amount=position.amount,
                )
            self.risk_manager.halt(
                f"Dashboard close state requires review for {symbol}; check exchange orders before retrying"
            )
            return {
                "success": False,
                "message": f"Close could not be safely confirmed ({type(exc).__name__}). Check the exchange order before retrying.",
                "halted": self.risk_manager._is_halted,
            }
        finally:
            self._cycle_lock.release()

    def _pending_external_close_accounting(self) -> list[tuple[str, str, str, dict]]:
        """Find incomplete Demo closes whose audit and order ledger uniquely prove their order pair."""
        list_events = getattr(self.risk_manager.store, "list_events", None)
        list_trades = getattr(self.risk_manager.store, "list_trades", None)
        list_orders = getattr(self.risk_manager.store, "list_order_intents", None)
        if not callable(list_events) or not callable(list_trades) or not callable(list_orders):
            return []
        try:
            events = [
                *list_events(1000, event_type="external_close_reconciled"),
                *list_events(1000, event_type="sell_dust_reconciled"),
            ]
            trades = list_trades(1000)
            orders = list_orders(5000)
            completed_ids = set()
            for event_type in ("external_close_accounting_completed", "closed_trade_accounting_completed"):
                for event in list_events(1000, event_type=event_type):
                    details = event.get("details", {}) if isinstance(event, dict) else {}
                    if isinstance(details, dict) and details.get("sell_order_id"):
                        completed_ids.add(str(details["sell_order_id"]))
        except Exception as exc:
            logger.warning("Could not inspect closed-trade reconciliation records (%s)", type(exc).__name__)
            return []
        candidates = []
        for event in events:
            details = event.get("details", {}) if isinstance(event, dict) else {}
            if not isinstance(details, dict) or details.get("accounting_complete") is not False:
                continue
            symbol = details.get("symbol")
            sell_id = str(details.get("sell_order_id") or "")
            if not sell_id:
                sell_id = str(details.get("order_id") or "")
            if (not isinstance(symbol, str) or not sell_id.isdigit()
                    or sell_id in completed_ids):
                continue
            matches = [row for row in trades if isinstance(row, dict)
                       and row.get("action") == "SELL" and row.get("symbol") == symbol
                       and str(row.get("order_id") or "") == sell_id
                       and (row.get("accounting_complete") is False or row.get("pnl") is None)]
            if len(matches) == 1:
                saved = matches[0]
                buy_id = str(details.get("buy_order_id") or saved.get("entry_order_id") or "")
                if not buy_id.isdigit():
                    # Legacy dust-close audits did not store the entry order id.
                    # Recover it only when one applied BUY intent matches the
                    # market, entry price, and entry timestamp unambiguously.
                    try:
                        entry_price = Decimal(str(saved.get("entry_price")))
                        entry_time = datetime.fromisoformat(str(saved.get("entry_time")).replace("Z", "+00:00"))
                        possible = []
                        for order in orders:
                            if (str(order.get("symbol")) != symbol
                                    or str(order.get("side", "")).lower() != "buy"
                                    or str(order.get("state", "")).upper() != "FILLED"
                                    or not order.get("applied")
                                    or not str(order.get("exchange_order_id") or "").isdigit()):
                                continue
                            average = Decimal(str(order.get("average") or 0))
                            created = datetime.fromisoformat(str(order.get("created_at")).replace("Z", "+00:00"))
                            if (average.is_finite() and average > 0
                                    and abs(average - entry_price) <= max(Decimal("0.00000001"), entry_price * Decimal("0.00000001"))
                                    and abs((created - entry_time).total_seconds()) <= 600):
                                possible.append(str(order["exchange_order_id"]))
                        if len(possible) == 1:
                            buy_id = possible[0]
                    except (InvalidOperation, TypeError, ValueError, KeyError):
                        buy_id = ""
                if buy_id.isdigit():
                    candidates.append((symbol, buy_id, sell_id, saved))
        return candidates

    def _verified_closed_position_fee_debits(
        self, symbol: str, buy_order_id: str, sell_order_id: str,
        bought_at: datetime, sold_at: datetime, net_bought: Decimal, tolerance: Decimal,
    ) -> Decimal:
        """Replay prior verified fee debits charged to this position's inventory."""
        asset = symbol.split("/", 1)[0]
        events = self.risk_manager.store.list_events(2000, event_type="verified_asset_fee_reconciled")
        deductions = []
        for event in events:
            details = event.get("details", {})
            if details.get("position_symbol") != symbol or details.get("asset") != asset:
                continue
            at = self._parse_utc_timestamp(event.get("created_at"))
            if at is None:
                raise ValueError("invalid fee reconciliation timestamp")
            if bought_at < at < sold_at:
                deductions.append((at, event["id"], details))

        remaining = net_bought
        seen_order_ids = {buy_order_id, sell_order_id}
        for _, _, details in sorted(deductions, key=lambda row: (row[0], row[1])):
            order_ids = details.get("order_ids")
            if (details.get("evidence") != "complete Binance private fills matched saved terminal orders"
                    or not isinstance(order_ids, list) or not 0 < len(order_ids) < 20
                    or any(not isinstance(order_id, str) or not order_id.isdigit() for order_id in order_ids)
                    or len(set(order_ids)) != len(order_ids)
                    or seen_order_ids.intersection(order_ids)):
                raise ValueError("invalid or duplicate fee deduction evidence")
            seen_order_ids.update(order_ids)

            prior_baseline, new_baseline, total_fee, baseline_fee, position_fee, expected, reported = (
                Decimal(str(details.get(key))) for key in (
                    "previous_baseline", "new_baseline", "verified_fee_amount",
                    "baseline_fee_amount", "position_fee_amount", "expected_balance_before", "reported_balance",
                )
            )
            values = (prior_baseline, new_baseline, total_fee, baseline_fee, position_fee, expected, reported)
            if (any(not value.is_finite() or value < 0 for value in values)
                    or position_fee <= 0
                    or abs(prior_baseline - new_baseline - baseline_fee) > tolerance
                    or abs(total_fee - baseline_fee - position_fee) > tolerance
                    or abs(expected - prior_baseline - remaining) > tolerance
                    or abs(reported - new_baseline - (remaining - position_fee)) > tolerance
                    or remaining <= position_fee):
                raise ValueError("fee deductions do not match the position balance history")
            remaining -= position_fee
        return net_bought - remaining

    def reconcile_closed_external_trade(self, symbol: str | None = None, sell_order_id: str | None = None) -> dict:
        """Promote a previously reconciled Demo close only after re-verifying private fills."""
        if not (self.config.exchange.paper_trading and self.config.exchange.paper_environment == "demo"):
            return {"success": False, "message": "Closed-trade review is only available for the configured Binance Demo account."}
        if getattr(self.exchange, "is_fallback_simulated", False):
            return {"success": False, "message": "Authenticated Binance Demo access is unavailable; no records were changed."}
        if not self._cycle_lock.acquire(timeout=10):
            return {"success": False, "message": "The bot is checking the account. Wait and try again."}
        try:
            # Reviewing historical accounting is never permission to trade.
            # Pause entries first and keep them paused on both success and error.
            self.risk_manager.set_exit_only()
            candidates = self._pending_external_close_accounting()
            if symbol is not None or sell_order_id is not None:
                if (not isinstance(symbol, str) or not isinstance(sell_order_id, str)
                        or not sell_order_id.isdigit() or len(sell_order_id) > 32):
                    return {"success": False, "message": "Choose a valid closed trade; no records were changed."}
                candidates = [item for item in candidates
                              if item[0] == symbol and str(item[2]) == sell_order_id]
            if len(candidates) != 1:
                return {"success": False, "message": "That closed trade is not uniquely eligible for review; no records were changed."}
            symbol, buy_order_id, sell_order_id, saved = candidates[0]
            if symbol not in {pair.strip() for pair in self.config.strategy.trading_pairs}:
                return {"success": False, "message": "The saved market is no longer configured; no records were changed."}
            if symbol in self.risk_manager.open_positions or self.risk_manager.store.unresolved_orders():
                return {"success": False, "message": "Review is blocked while a bot position or unresolved order exists."}
            balance, open_orders = self.exchange.fetch_account_snapshot()
            if open_orders:
                # A closed trade can be verified while other positions have
                # exchange-native protection. Require a full fresh account
                # check of all those stops before reading the closed fills.
                base_asset = symbol.split("/", 1)[0]
                if any(not isinstance(order, dict) or not order.get("symbol")
                       or str(order["symbol"]).split("/", 1)[0] == base_asset for order in open_orders):
                    return {"success": False, "message": "The closed asset still has an open order. Accounting review is blocked."}
                protected = tuple(sorted(pos.symbol for pos in self.risk_manager.open_positions.values()
                                         if pos.stop_policy == "exchange"))
                if (not protected or not self._reconcile_exchange_state(require_verified_stops=protected)):
                    return {"success": False, "message": "Other exchange orders could not be verified as protective stops. Accounting review is blocked."}
                balance = self._last_account_balance
            base = symbol.split("/", 1)[0]
            baseline = self.risk_manager.store.read_state("baseline_asset_balances") or {}
            current_base = Decimal(str((balance.get("total") or {}).get(base) or 0))
            if (base not in baseline or not current_base.is_finite()
                    or abs(current_base - Decimal(str(baseline[base]))) > Decimal("0.00000002")):
                return {"success": False, "message": "The current wallet balance no longer matches the recorded post-close dust. No records were changed."}
            buy = self.exchange.fetch_order(buy_order_id, symbol)
            sell = self.exchange.fetch_order(sell_order_id, symbol)
            for order, order_id, side in ((buy, buy_order_id, "buy"), (sell, sell_order_id, "sell")):
                if (not isinstance(order, dict) or str(order.get("id")) != order_id
                        or str(order.get("symbol")) != symbol
                        or str(order.get("side", "")).lower() != side
                        or str(order.get("status", "")).lower() != "closed"):
                    return {"success": False, "message": f"Binance could not confirm the exact filled {side} order. No records were changed."}

            def verified_fills(order, order_id):
                expected = Decimal(str(order.get("filled") or 0))
                if not expected.is_finite() or expected <= 0:
                    raise ValueError("invalid order fill")
                fills = self.exchange.fetch_order_trades(order_id, symbol)
                if not isinstance(fills, list) or not fills:
                    raise ValueError("private fills unavailable")
                total = Decimal("0")
                fees: dict[str, Decimal] = {}
                for fill in fills:
                    if not isinstance(fill, dict):
                        raise ValueError("invalid fill")
                    if fill.get("order") is not None and str(fill.get("order")) != order_id:
                        raise ValueError("fill belongs to another order")
                    if fill.get("symbol") is not None and str(fill.get("symbol")) != symbol:
                        raise ValueError("fill belongs to another market")
                    amount = Decimal(str(fill.get("amount")))
                    if not amount.is_finite() or amount <= 0:
                        raise ValueError("invalid fill quantity")
                    total += amount
                    entries = fill.get("fees")
                    if entries is None:
                        fee = fill.get("fee")
                        entries = [fee] if isinstance(fee, dict) else None
                    if not isinstance(entries, list) or not entries:
                        raise ValueError("fill commission unavailable")
                    for entry in entries:
                        if not isinstance(entry, dict) or entry.get("currency") is None or entry.get("cost") is None:
                            raise ValueError("invalid fill commission")
                        cost = Decimal(str(entry["cost"]))
                        if not cost.is_finite() or cost < 0:
                            raise ValueError("invalid fill commission")
                        currency = str(entry["currency"])
                        fees[currency] = fees.get(currency, Decimal("0")) + cost
                tolerance = max(Decimal("0.0000000001"), expected * Decimal("0.00000001"))
                if abs(total - expected) > tolerance or not fees:
                    raise ValueError("fill sum does not match order")
                return total, [{"currency": currency, "cost": str(cost)} for currency, cost in fees.items()]

            stage = "private fills"
            try:
                bought, buy_fees = verified_fills(buy, buy_order_id)
                sold, sell_fees = verified_fills(sell, sell_order_id)
                stage = "saved trade"
                buy_avg = Decimal(str(buy.get("average") or 0))
                sell_avg = Decimal(str(sell.get("average") or 0))
                stored_amount = Decimal(str(saved.get("amount")))
                stored_entry = Decimal(str(saved.get("entry_price")))
                stored_exit = Decimal(str(saved.get("price")))
                if (not all(x.is_finite() and x > 0 for x in
                            (bought, sold, buy_avg, sell_avg, stored_amount, stored_entry, stored_exit))
                        or sold > bought
                        or abs(sold - stored_amount) > Decimal("0.00000002")
                        or abs(buy_avg - stored_entry) > max(Decimal("0.00000001"), buy_avg * Decimal("0.00000001"))
                        or abs(sell_avg - stored_exit) > max(Decimal("0.00000001"), sell_avg * Decimal("0.00000001"))):
                    raise ValueError("saved trade does not match the verified exchange fills")
                base_bought_fee = sum((Decimal(fee["cost"]) for fee in buy_fees if fee["currency"] == base), Decimal("0"))
                base_sold_fee = sum((Decimal(fee["cost"]) for fee in sell_fees if fee["currency"] == base), Decimal("0"))
                net_bought = bought - base_bought_fee
                stage = "remaining balance"
                expected_dust = net_bought - sold - base_sold_fee
                if expected_dust < 0:
                    raise ValueError("verified fees imply a negative residual")
                event_rows = [
                    *self.risk_manager.store.list_events(2000, event_type="external_close_reconciled"),
                    *self.risk_manager.store.list_events(2000, event_type="sell_dust_reconciled"),
                ]
                prior = [event.get("details", {}) for event in event_rows
                         if isinstance(event, dict) and isinstance(event.get("details"), dict)
                         and event["details"].get("symbol") == symbol
                         and str(event["details"].get("sell_order_id") or event["details"].get("order_id")) == sell_order_id]
                if len(prior) != 1:
                    raise ValueError("the closed-trade audit record is not unique")
                recorded_dust = Decimal(str(prior[0].get("remaining_dust")))
                tolerance = Decimal("0.00000002")
                if not recorded_dust.is_finite() or recorded_dust < 0:
                    raise ValueError("invalid recorded remaining balance")
                buy_time = buy.get("timestamp") or (buy.get("info") or {}).get("transactTime") or (buy.get("info") or {}).get("updateTime")
                sell_time = sell.get("timestamp") or (sell.get("info") or {}).get("transactTime") or (sell.get("info") or {}).get("updateTime")
                bought_at = datetime.fromtimestamp(int(buy_time) / 1000, tz=timezone.utc)
                sold_at = datetime.fromtimestamp(int(sell_time) / 1000, tz=timezone.utc)
                if sold_at <= bought_at:
                    raise ValueError("sell timestamp does not follow the buy")
                position_fee_debits = Decimal("0")
                if expected_dust - recorded_dust > tolerance:
                    position_fee_debits = self._verified_closed_position_fee_debits(
                        symbol, buy_order_id, sell_order_id, bought_at, sold_at, net_bought, tolerance,
                    )
                    expected_dust -= position_fee_debits
                if expected_dust < 0 or abs(expected_dust - recorded_dust) > tolerance:
                    raise ValueError("verified residual does not match the recorded account reconciliation")
                stage = "commission valuation"
                buy_fee_quote = self._fee_quote_cost(
                    {"fees": buy_fees}, symbol, float(buy_avg), self._third_asset_fee_prices({"fees": buy_fees}, symbol)
                )
                sell_fee_quote = self._fee_quote_cost(
                    {"fees": sell_fees}, symbol, float(sell_avg), self._third_asset_fee_prices({"fees": sell_fees}, symbol)
                )
                if buy_fee_quote is None or sell_fee_quote is None:
                    raise ValueError("a verified commission cannot be valued in the quote currency")
                # Cross-market fee debits explain inventory usage. They belong
                # to their own fills and are not charged again to this sale.
                # Allocate the entry commission only to the sold quantity.
                entry_fee_allocated = Decimal(str(buy_fee_quote)) * sold / net_bought
                total_fee = entry_fee_allocated + Decimal(str(sell_fee_quote))
                net_pnl = (sell_avg - buy_avg) * sold - total_fee
                pnl_pct = net_pnl / (buy_avg * sold) * Decimal("100")
                updated = dict(saved)
                updated.update({
                    "entry_price": float(buy_avg), "price": float(sell_avg),
                    "amount": float(sold), "fee": float(total_fee),
                    "pnl": float(net_pnl), "pnl_pct": float(pnl_pct),
                    "accounting_complete": True,
                })
            except Exception as exc:
                logger.warning("Closed Demo trade review failed for %s at %s (%s)", symbol, stage, type(exc).__name__)
                return {"success": False, "message": f"Verification failed at {stage}. The trade remains pending review."}

            update_trade = getattr(self.risk_manager.store, "update_trade_by_order_id", None)
            if not callable(update_trade) or not update_trade(sell_order_id, symbol, updated):
                return {"success": False, "message": "The saved trade was not uniquely matched in durable storage. No record was changed."}
            # The uniquely matched durable ledger row is authoritative. Runtime
            # history can be empty after a cache refresh or contain stale duplicate
            # objects; neither should prevent a verified exchange close from being
            # recorded or leave performance metrics inconsistent with the ledger.
            record = TradeRecord(
                symbol=symbol, side="long", entry_price=float(buy_avg),
                exit_price=float(sell_avg), amount=float(sold),
                entry_time=str(updated.get("entry_time") or ""),
                exit_time=str(updated.get("timestamp") or ""),
                pnl=float(net_pnl), pnl_pct=float(pnl_pct),
                reason=str(updated.get("reason") or ""), fee=float(total_fee),
                accounting_complete=True, strategy=str(updated.get("strategy") or ""),
                route=str(updated.get("route") or ""), regime=str(updated.get("regime") or ""),
                r_multiple=(float(updated["r_multiple"]) if updated.get("r_multiple") is not None else None),
                order_id=sell_order_id, simulated=bool(updated.get("simulated", False)),
            )
            matching_indices = [index for index, cached in enumerate(self.risk_manager.trade_history)
                                if cached.symbol == symbol and str(cached.order_id) == sell_order_id]
            if matching_indices:
                first = matching_indices[0]
                self.risk_manager.trade_history = [
                    cached for index, cached in enumerate(self.risk_manager.trade_history)
                    if index not in matching_indices
                ]
                self.risk_manager.trade_history.insert(min(first, len(self.risk_manager.trade_history)), record)
            else:
                self.risk_manager.trade_history.append(record)
            # Rebuild today's realized daily counter from the now-complete ledger.
            # This is idempotent across retries/restarts and includes any other
            # completed trades from the same UTC day.
            today = datetime.now(timezone.utc).date()
            self.risk_manager._reset_daily_if_needed()
            daily_risk_saved = True
            if self.risk_manager._daily_loss_reset_date == today:
                daily_pnl = 0.0
                for trade in self.risk_manager.trade_history:
                    try:
                        closed_at = datetime.fromisoformat(trade.exit_time.replace("Z", "+00:00"))
                    except (TypeError, ValueError):
                        continue
                    if closed_at.tzinfo is None:
                        closed_at = closed_at.replace(tzinfo=timezone.utc)
                    if (trade.accounting_complete and trade.pnl is not None
                            and closed_at.astimezone(timezone.utc).date() == today):
                        daily_pnl += float(trade.pnl)
                self.risk_manager._daily_loss = daily_pnl
                try:
                    self.risk_manager._save_daily_state()
                except Exception:
                    daily_risk_saved = False
                    self.risk_manager.halt("Reconciled trade P&L is saved, but daily risk state needs review")
            self.risk_manager.store.append_event("closed_trade_accounting_completed", {
                "symbol": symbol, "buy_order_id": buy_order_id, "sell_order_id": sell_order_id,
                "buy_fills": str(bought), "sell_fills": str(sold),
                "entry_fee_quote_allocated": str(entry_fee_allocated),
                "exit_fee_quote": str(sell_fee_quote), "fee_quote_total": str(total_fee),
                "realized_pnl_net": str(net_pnl), "remaining_dust": str(expected_dust),
                "other_trade_fees_debited_from_position": str(position_fee_debits),
                "source": "verified Binance Demo private fills",
                "daily_risk_state_saved": daily_risk_saved,
            })
            self.risk_manager.set_exit_only()
            previous_halt = self.risk_manager._halt_reason
            if (not open_orders or not self.risk_manager._is_halted
                    or previous_halt == f"Partial sell for {symbol} was reconciled; manual review required"
                    or RiskManager.is_protected_accounting_review_halt(previous_halt)):
                self.risk_manager.halt("Closed-trade accounting reviewed; operator review required before resuming")
            return {"success": True, "accounting_complete": True, "pnl": round(float(net_pnl), 8),
                    "fee": round(float(total_fee), 8), "message": (
                        "Binance Demo fills and fees were re-verified. The closed trade’s net P&L is now reconciled."
                        if daily_risk_saved else
                        "The closed trade’s net P&L is reconciled, but the daily risk record needs review; trading remains halted."
                    )}
        except Exception as exc:
            logger.exception("Closed Demo trade accounting review failed")
            return {"success": False, "message": f"Closed-trade review failed safely ({type(exc).__name__}); no exchange orders were sent."}
        finally:
            self._cycle_lock.release()

    def reconcile_external_close(self, symbol: str, buy_order_id: str, sell_order_id: str) -> dict:
        """Reconcile a user-confirmed external paper sell without submitting orders.

        Both fills, the absence of open orders, and the remaining wallet balance
        must agree with the saved position. Accounting is deliberately marked
        incomplete only when private fills do not prove every historical fee.
        """
        if not self.config.exchange.paper_trading or self.config.exchange.paper_environment != "demo":
            return {"success": False, "message": "This recovery is only available for the configured Binance Demo account."}
        if getattr(self.exchange, "is_fallback_simulated", False):
            return {"success": False, "message": "Authenticated Binance Demo access is unavailable; no records were changed."}
        if symbol not in {pair.strip() for pair in self.config.strategy.trading_pairs}:
            return {"success": False, "message": "That market is not configured for this bot."}
        if not all(isinstance(x, str) and x.isdigit() and len(x) <= 32 for x in (buy_order_id, sell_order_id)):
            return {"success": False, "message": "Enter the numeric Binance buy and sell order numbers."}
        if not self._cycle_lock.acquire(timeout=10):
            return {"success": False, "message": "The bot is checking the account. Wait and try again."}
        try:
            position = self.risk_manager.open_positions.get(symbol)
            if not position or position.stop_order_id:
                return {"success": False, "message": "Recovery requires the tracked position with no saved exchange stop."}
            self.risk_manager.set_exit_only()
            if str(position.order_id) != buy_order_id:
                return {"success": False, "message": "The buy order number does not match the bot's saved position."}
            balance, open_orders = self.exchange.fetch_account_snapshot()
            if open_orders:
                return {"success": False, "message": "An exchange order is still open. No records were changed."}
            buy = self.exchange.fetch_order(buy_order_id, symbol)
            sell = self.exchange.fetch_order(sell_order_id, symbol)
            if not isinstance(buy, dict) or not isinstance(sell, dict):
                return {"success": False, "message": "Binance did not return both orders. No records were changed."}
            if (str(buy.get("id")) != buy_order_id or str(buy.get("symbol")) != symbol
                    or str(buy.get("side", "")).lower() != "buy"
                    or str(buy.get("status", "")).lower() != "closed"):
                return {"success": False, "message": "The specified buy is not a confirmed filled order for this market."}
            if (str(sell.get("id")) != sell_order_id or str(sell.get("symbol")) != symbol
                    or str(sell.get("side", "")).lower() != "sell"
                    or str(sell.get("status", "")).lower() != "closed"):
                return {"success": False, "message": "The specified sell is not a confirmed filled order for this market."}
            try:
                order_amounts = [Decimal(str(order.get("amount"))) for order in (buy, sell)]
                fill_amounts = [Decimal(str(order.get("filled"))) for order in (buy, sell)]
                full_fills = all(value.is_finite() and value > 0 for value in (*order_amounts, *fill_amounts)) and all(
                    abs(amount - filled) <= max(Decimal("0.0000000001"), amount * Decimal("0.00000001"))
                    for amount, filled in zip(order_amounts, fill_amounts)
                )
            except (InvalidOperation, TypeError, ValueError):
                full_fills = False
            if not full_fills:
                return {"success": False, "message": "Both Binance orders must have complete fills before recovery."}
            # The exchange order history must establish that the sell followed
            # this buy. Do not let an unrelated older sell be used to clear the
            # bot's saved position.
            buy_time = buy.get("timestamp") or (buy.get("info") or {}).get("transactTime") or (buy.get("info") or {}).get("updateTime")
            sell_time = sell.get("timestamp") or (sell.get("info") or {}).get("transactTime") or (sell.get("info") or {}).get("updateTime")
            try:
                buy_time_d, sell_time_d = Decimal(str(buy_time)), Decimal(str(sell_time))
            except (InvalidOperation, TypeError, ValueError):
                return {"success": False, "message": "Binance did not provide usable timestamps for both fills; operator review is required."}
            if (not buy_time_d.is_finite() or not sell_time_d.is_finite()
                    or buy_time_d <= 0 or sell_time_d <= buy_time_d):
                return {"success": False, "message": "The Binance sell does not clearly follow the recorded buy; no records were changed."}
            base = symbol.split("/", 1)[0]
            net_bought = self._net_base_filled(buy, symbol)
            sell_fees = self._order_fee_entries(sell)
            sold = Decimal(str(sell.get("filled") or 0))
            gross_bought = Decimal(str(buy.get("filled") or 0))
            buy_fee_quote = self._resolve_fee_quote_cost(
                buy, symbol, float(buy.get("average") or 0)
            )
            if net_bought is None:
                # Order-detail responses often omit commissions. Recover the
                # base-asset commission only from the complete private fill
                # ledger, and require the fill quantities to match the order.
                try:
                    fills = self.exchange.fetch_order_trades(buy_order_id, symbol)
                    if not isinstance(fills, list) or not fills:
                        raise ValueError("buy fill fees unavailable")
                    fill_total = Decimal("0")
                    base_fee = Decimal("0")
                    for fill in fills:
                        if not isinstance(fill, dict):
                            raise ValueError("invalid buy fill response")
                        fill_amount = Decimal(str(fill.get("amount")))
                        fees = self._order_fee_entries(fill)
                        if not fill_amount.is_finite() or fill_amount <= 0 or fees is None:
                            raise ValueError("buy fill fee details unavailable")
                        fill_total += fill_amount
                        for fee in fees:
                            fee_cost = Decimal(str(fee["cost"]))
                            if not fee_cost.is_finite() or fee_cost < 0:
                                raise ValueError("invalid buy fill fee")
                            if str(fee["currency"]) == base:
                                base_fee += fee_cost
                    fee_tolerance = max(Decimal("0.0000000001"), gross_bought * Decimal("0.00000001"))
                    net_bought = gross_bought - base_fee
                    if abs(fill_total - gross_bought) > fee_tolerance or not net_bought.is_finite() or net_bought <= 0:
                        raise ValueError("buy fill quantity mismatch")
                except Exception:
                    return {"success": False, "message": "Binance buy commissions could not be verified from fills; no records were changed."}
            bought = net_bought
            exit_price = Decimal(str(sell.get("average") or 0))
            if sell_fees is None:
                # CCXT's fetch_order response may omit per-fill commissions.
                # Reconstruct them only from authenticated fills whose summed
                # quantity exactly agrees with the confirmed order quantity.
                try:
                    fills = self.exchange.fetch_order_trades(sell_order_id, symbol)
                    if not isinstance(fills, list) or not fills:
                        raise ValueError("fill fee details unavailable")
                    fill_total = Decimal("0")
                    aggregate_fees = {}
                    for fill in fills:
                        if not isinstance(fill, dict):
                            raise ValueError("invalid fill response")
                        fill_amount = Decimal(str(fill.get("amount")))
                        if not fill_amount.is_finite() or fill_amount <= 0:
                            raise ValueError("invalid fill amount")
                        fill_total += fill_amount
                        entries = fill.get("fees")
                        if entries is None:
                            fee = fill.get("fee")
                            entries = [fee] if isinstance(fee, dict) else None
                        if not isinstance(entries, list) or not entries:
                            raise ValueError("fill fee details unavailable")
                        for entry in entries:
                            if not isinstance(entry, dict) or entry.get("currency") is None or entry.get("cost") is None:
                                raise ValueError("invalid fill fee response")
                            fee_cost = Decimal(str(entry["cost"]))
                            if not fee_cost.is_finite() or fee_cost < 0:
                                raise ValueError("invalid fill fee amount")
                            currency = str(entry["currency"])
                            aggregate_fees[currency] = aggregate_fees.get(currency, Decimal("0")) + fee_cost
                    fee_tolerance = max(Decimal("0.0000000001"), sold * Decimal("0.00000001"))
                    if abs(fill_total - sold) > fee_tolerance or not aggregate_fees:
                        raise ValueError("fill quantities do not match the sell order")
                    sell_fees = [{"currency": currency, "cost": str(cost)}
                                 for currency, cost in aggregate_fees.items()]
                except Exception:
                    return {"success": False, "message": "Binance sell commissions could not be verified; no records were changed."}
            try:
                if any(not Decimal(str(fee["cost"])).is_finite() or Decimal(str(fee["cost"])) < 0
                       for fee in sell_fees):
                    raise ValueError("invalid commission")
            except (InvalidOperation, TypeError, ValueError, KeyError):
                return {"success": False, "message": "Binance sell commission data is invalid; no records were changed."}
            sell_fee_quote = self._resolve_fee_quote_cost(
                {"fees": sell_fees}, symbol, float(exit_price)
            )
            baseline = self.risk_manager.store.read_state("baseline_asset_balances") or {}
            base_fee = sum((Decimal(str(fee["cost"])) for fee in sell_fees
                            if fee.get("currency") == base), Decimal("0"))
            expected_residual = bought - sold - base_fee
            total_base = Decimal(str((balance.get("total") or {}).get(base) or 0))
            baseline_known = base in baseline
            actual_residual = total_base - Decimal(str(baseline[base])) if baseline_known else total_base
            if (not all(x.is_finite() for x in (bought, gross_bought, sold, exit_price, expected_residual, actual_residual))
                    or bought <= 0 or sold <= 0 or exit_price <= 0 or sold > bought
                    or abs(bought - Decimal(str(position.amount))) > Decimal("0.00000002")
                    or expected_residual < 0 or actual_residual < 0
                    or abs(expected_residual - actual_residual) > Decimal("0.00000002")):
                return {"success": False, "message": "The order fills do not match the remaining Binance balance. No records were changed."}
            if expected_residual and not self._below_minimum_notional(symbol, expected_residual):
                return {"success": False, "message": "A tradable amount remains in Binance; protect or close it before recovery."}
            unresolved = self.risk_manager.store.unresolved_orders()
            buy_intents = [x for x in unresolved if x.get("symbol") == symbol
                           and str(x.get("side", "")).lower() == "buy"
                           and str(x.get("exchange_order_id") or "") == buy_order_id]
            sell_intents = [x for x in unresolved if x.get("symbol") == symbol
                            and str(x.get("side", "")).lower() == "sell"]
            if (len(unresolved) != 2 or any(x.get("symbol") != symbol for x in unresolved)
                    or len(buy_intents) != 1 or len(sell_intents) != 1):
                return {"success": False, "message": "The unresolved exchange records do not uniquely match this buy and sell. No records were changed."}
            buy_intent, sell_intent = buy_intents[0], sell_intents[0]
            if buy_intent["state"] not in self.risk_manager.store.TERMINAL:
                self.risk_manager.store.update_order(buy_intent["client_order_id"], "FILLED", exchange_order_id=buy_order_id,
                                                     filled=str(buy.get("filled")), average=str(buy.get("average")), response=buy)
            if sell_intent["state"] in {"UNKNOWN", "SUBMITTED"}:
                # Resolve the bot's ambiguous sell by its unique client ID. A
                # confirmed absence means the supplied Binance sell was manual;
                # an API error is not treated as absence and keeps the halt.
                submitted_sell = self.exchange.fetch_order_by_client_id(sell_intent["client_order_id"], symbol)
                if submitted_sell is None:
                    self.risk_manager.store.update_order(
                        sell_intent["client_order_id"], "REJECTED",
                        response={"result": "confirmed_absent_during_external_close_reconciliation"},
                    )
                elif (not isinstance(submitted_sell, dict)
                      or str(submitted_sell.get("id")) != sell_order_id
                      or str(submitted_sell.get("side", "")).lower() != "sell"
                      or str(submitted_sell.get("status", "")).lower() != "closed"):
                    return {"success": False, "message": "The bot's ambiguous sell does not match the Binance sell shown. No records were changed."}
                else:
                    exchange_client_id = str(submitted_sell.get("clientOrderId") or "")
                    if exchange_client_id and exchange_client_id != sell_intent["client_order_id"]:
                        return {"success": False, "message": "Binance returned a different client order number; no records were changed."}
                    self.risk_manager.store.update_order(
                        sell_intent["client_order_id"], "FILLED", exchange_order_id=sell_order_id,
                        filled=str(submitted_sell.get("filled")), average=str(submitted_sell.get("average")),
                        response=submitted_sell,
                    )
            elif str(sell_intent.get("exchange_order_id") or "") != sell_order_id:
                return {"success": False, "message": "The unresolved sell record points to a different Binance order. No records were changed."}
            # Only restore complete accounting after the private order/fill
            # evidence, net acquired quantity and residual wallet dust agree.
            if buy_fee_quote is not None and sell_fee_quote is not None:
                position.entry_fee_quote = buy_fee_quote
                position.accounting_complete = True
                if not self.risk_manager._save_positions():
                    self.risk_manager.halt(f"Verified fee recovery could not be saved for {symbol}; operator review required")
                    return {"success": False, "message": "Verified fees could not be saved safely. Trading remains halted."}
            else:
                self.risk_manager.mark_position_accounting_incomplete(symbol)
            record = self.risk_manager.close_position(
                symbol, float(exit_price), "Closed manually on Binance Demo; reconciliation reviewed",
                fee_cost=sell_fee_quote, closed_amount=float(sold),
            )
            if not record:
                raise RuntimeError("Could not persist the externally closed position")
            self._log_closed_trade(record, record.reason, float(exit_price), sell_order_id)
            updated = dict(baseline)
            updated[base] = str(total_base)
            self.risk_manager.store.write_state("baseline_asset_balances", updated)
            self.risk_manager.store.mark_order_applied(buy_intent["client_order_id"])
            self.risk_manager.store.mark_order_applied(sell_intent["client_order_id"])
            self.risk_manager.store.append_event("external_close_reconciled", {
                "symbol": symbol, "buy_order_id": buy_order_id, "sell_order_id": sell_order_id,
                "buy_net_amount": str(bought), "sell_filled": str(sold),
                "remaining_dust": str(expected_residual), "baseline_was_missing": not baseline_known,
                "remaining_balance_after_rebaseline": str(total_base),
                "accounting_complete": bool(record.accounting_complete),
            })
            self._last_account_balance = balance
            self._last_account_error = ""
            clean = self._reconcile_exchange_state()
            # Reconciliation repairs records only. Do not let a successful
            # account check silently reactivate entries after an external close.
            self.risk_manager.set_exit_only()
            if clean:
                self.risk_manager.halt("Demo close reconciled; operator review required before resuming")
            return {"success": clean, "accounting_complete": bool(record.accounting_complete),
                    "message": ("The Demo sell, fills, fees and remaining dust now match Binance. Net P&L has been reconciled; review the safety halt before resuming." if record.accounting_complete else
                                "The Demo sell and remaining dust now match Binance, but a fee could not be valued. Accounting remains pending review.") if clean else
                    f"External close was recorded, but account reconciliation still fails: {self._last_account_error or self.risk_manager._halt_reason}"}
        except Exception as exc:
            logger.exception("External close reconciliation failed for %s", symbol)
            self.risk_manager.halt(f"External Demo close recovery failed for {symbol}; operator review required")
            return {"success": False, "message": f"Recovery could not be completed safely ({type(exc).__name__}). Trading remains halted."}
        finally:
            self._cycle_lock.release()

    def pause_entries(self) -> tuple[bool, str]:
        """Serialize the entry pause against order cycles and durably record it."""
        if not self._cycle_lock.acquire(timeout=30):
            return False, "The trading cycle is still busy. Pause was not confirmed; retry and verify the status."
        try:
            self.risk_manager.set_exit_only()
            return True, "New entries paused. Existing positions remain monitored."
        except Exception:
            self.risk_manager.halt("Entry pause could not be saved; operator review required")
            logger.exception("Could not persist entry pause")
            return False, "Pause could not be saved. Trading is halted; inspect service logs."
        finally:
            self._cycle_lock.release()

    def reconcile_orders_only(self) -> tuple[bool, str]:
        """Reconcile saved order intents and account state without running a strategy cycle.

        This operator action is deliberately reconciliation-only: it serializes
        against the worker, durably pauses new entries before contacting the
        exchange, and leaves entries paused even when reconciliation succeeds.
        """
        if not self._cycle_lock.acquire(timeout=10):
            return False, "The bot is busy checking the account. Wait briefly and try again; no order was sent."
        risk = self.risk_manager
        try:
            risk.set_exit_only()
            # Resolve only terminal, confirmed zero-fill intents first. The
            # complete account pass below still has to validate balances,
            # positions, protective orders, and exchange open orders.
            self._reconcile_terminal_no_fill_order_intents()
            reconciled = self._reconcile_exchange_state()
            # Keep this action incapable of re-enabling entries, even if a
            # successful account check clears a transient reconciliation halt.
            risk.set_exit_only()
            if not reconciled:
                detail = self._last_account_error or risk._halt_reason or "account state still needs review"
                return False, f"Reconciliation is still incomplete: {detail}. Entries remain paused; no order was sent."
            unresolved = risk.store.unresolved_orders()
            if unresolved:
                return False, f"{len(unresolved)} order record(s) still need exchange confirmation. Entries remain paused; no order was sent."
            return True, "Binance order and account checks passed. Entries remain paused. Review the account status before choosing Resume."
        except Exception as exc:
            try:
                risk.set_exit_only()
            except Exception:
                risk.halt("Order reconciliation pause could not be saved; operator review required")
            logger.exception("Dashboard reconciliation-only action failed")
            return False, f"Reconciliation could not be completed ({type(exc).__name__}). Entries remain paused; no order was sent."
        finally:
            self._cycle_lock.release()

    def review_demo_account_reset(self) -> tuple[bool, str]:
        """Rebase a deliberately reset Demo account, but leave entries paused."""
        if not self._cycle_lock.acquire(timeout=10):
            return False, "The trading worker is busy. Wait for the current account check and try again."
        try:
            risk = self.risk_manager
            reason = risk._halt_reason
            is_equity_halt = (
                reason.startswith("Daily equity drawdown limit reached:")
                or risk.is_rolling_drawdown_halt(reason)
            )
            if not (self.config.exchange.paper_trading and self.config.exchange.paper_environment == "demo"):
                return False, "This recovery is only available for the configured Binance Demo account."
            if not risk._is_halted or not is_equity_halt:
                return False, "No daily or rolling equity drawdown halt is available for Demo reset review."
            if risk.open_positions or risk.store.unresolved_orders():
                return False, "Review is blocked while bot positions or unresolved orders remain."

            # Keep entries paused even if a later private-account check fails.
            risk.set_exit_only()
            if not self._reconcile_exchange_state(allow_demo_reset_rebaseline=True):
                detail = self._last_account_error or risk._halt_reason
                return False, f"Demo reset review failed; trading remains paused. {detail}"
            equity = self._bot_managed_equity()
            if not risk.acknowledge_demo_account_reset(float(equity)):
                risk.halt("Demo reset review could not be saved; operator review required")
                return False, "The Demo reset was checked, but risk state could not be saved. Trading remains halted."
            return True, "Demo reset reviewed and account baselines refreshed. New entries remain paused; use Resume entries after reviewing the account."
        except Exception as exc:
            self.risk_manager.halt("Demo reset review failed; operator review required")
            logger.exception("Could not review reset Binance Demo account (%s)", type(exc).__name__)
            return False, "Demo reset review failed. Trading remains halted; inspect the account check and service logs."
        finally:
            self._cycle_lock.release()

    def review_demo_balance_mismatch(self, asset: str) -> tuple[bool, str]:
        """Record one reviewed Demo balance difference without placing an order."""
        if not isinstance(asset, str) or not asset.isalnum() or len(asset) > 16:
            return False, "Select a valid mismatched asset. No order was sent."
        if not self._cycle_lock.acquire(timeout=10):
            return False, "The account check is busy. Wait and try again."
        try:
            if not (self.config.exchange.paper_trading and self.config.exchange.paper_environment == "demo"):
                return False, "Balance review is available only for Binance Demo. No order was sent."
            if getattr(self.exchange, "is_fallback_simulated", False):
                return False, "A verified Binance Demo account is required. No balance was changed."
            mismatch_marker = f"balance mismatch for configured asset {asset}:"
            if mismatch_marker not in str(self._last_account_error or ""):
                return False, "The selected asset is not the current reconciliation mismatch. Refresh and review again."
            if self.risk_manager.store.unresolved_orders():
                return False, "Review requires no unresolved order records. No balance was changed."

            balance, open_orders = self.exchange.fetch_account_snapshot()
            if (not isinstance(balance, dict) or not isinstance(balance.get("total"), dict)
                    or not isinstance(open_orders, list)):
                return False, "Binance returned an invalid account snapshot. No balance was changed."
            if open_orders:
                return False, "Binance still has open orders. Reconcile them before reviewing balances."
            baseline = self.risk_manager.store.read_state("baseline_asset_balances")
            if not isinstance(baseline, dict):
                return False, "The saved account baseline is missing or invalid. No balance was changed."
            configured = {pair.strip(): pair.strip().split("/")[0]
                          for pair in self.config.strategy.trading_pairs}
            if asset not in set(configured.values()):
                return False, "The selected asset is no longer configured. Refresh the account check."

            self.exchange.exchange.load_markets()
            symbols_by_base = {}
            tolerances = {}
            for symbol, base in configured.items():
                symbols_by_base.setdefault(base, []).append(symbol)
                market = self.exchange.exchange.market(symbol)
                precision = market.get("precision", {}).get("amount")
                exchange = self.exchange.exchange
                mode = getattr(exchange, "precisionMode", None)
                if mode == getattr(exchange, "TICK_SIZE", 4) and precision is not None:
                    step = Decimal(str(precision))
                elif mode == getattr(exchange, "DECIMAL_PLACES", 2) and precision is not None:
                    step = Decimal(1).scaleb(-int(precision))
                elif mode == getattr(exchange, "SIGNIFICANT_DIGITS", 3) and precision is not None:
                    reference = Decimal(str(balance["total"].get(base) or 1))
                    if not reference.is_finite() or reference <= 0:
                        reference = Decimal("1")
                    normalized = Decimal(str(self.exchange.amount_to_precision(symbol, reference)))
                    if not normalized.is_finite() or normalized <= 0 or int(precision) <= 0:
                        return False, f"Binance amount precision is invalid for {base}. No balance was changed."
                    step = Decimal(1).scaleb(normalized.adjusted() - int(precision) + 1)
                else:
                    return False, f"Binance amount precision is unsupported for {base}. No balance was changed."
                if not step.is_finite() or step <= 0:
                    return False, f"Binance amount precision is invalid for {base}. No balance was changed."
                tolerances[base] = tolerances.get(base, Decimal(0)) + step / 2

            totals = balance["total"]
            mismatches = {}
            local_by_base = {}
            for base, symbols in symbols_by_base.items():
                try:
                    reported = Decimal(str(totals.get(base) or 0))
                    saved = Decimal(str(baseline.get(base, "0")))
                    local = sum((Decimal(str(self.risk_manager.open_positions[symbol].amount))
                                 for symbol in symbols if symbol in self.risk_manager.open_positions), Decimal(0))
                except (InvalidOperation, TypeError, ValueError):
                    return False, f"Binance {base} balance or saved baseline is invalid. No balance was changed."
                if (not reported.is_finite() or reported < 0 or not saved.is_finite() or saved < 0
                        or not local.is_finite() or local < 0):
                    return False, f"Binance {base} balance or saved baseline is invalid. No balance was changed."
                local_by_base[base] = local
                expected = saved + local
                if abs(reported - expected) > tolerances[base]:
                    mismatches[base] = (reported, expected, reported - expected)
            if set(mismatches) != {asset}:
                detail = ", ".join(
                    f"{base} reported={reported}; expected={expected}; difference={difference}"
                    for base, (reported, expected, difference) in sorted(mismatches.items())
                ) or "no current balance mismatch"
                return False, (
                    f"Fresh account check found {detail}. No baseline was changed; "
                    "review the currently reported mismatch only."
                )
            reported, expected, difference = mismatches[asset]
            new_baseline = reported - local_by_base[asset]
            if not new_baseline.is_finite() or new_baseline < 0:
                return False, f"Binance {asset} balance is below the tracked position amount. No balance was changed."
            reviewer = getattr(self.risk_manager.store, "review_demo_asset_balance", None)
            review_details = {
                "asset": asset,
                "previous_baseline": str(baseline.get(asset, "0")),
                "account_balance": str(reported),
                "tracked_position_balance": str(local_by_base[asset]),
                "expected_balance_before": str(expected),
                "new_baseline": str(new_baseline),
                "difference": str(difference),
                "operator_review": True,
                "entries_remain_paused": True,
                "positions_preserved": True,
            }
            if not callable(reviewer) or not reviewer(
                    asset=asset, expected_baseline=dict(baseline),
                    new_baseline=str(new_baseline), details=review_details):
                return False, "The saved baseline changed during review. Refresh the account check and retry."

            self.risk_manager.set_exit_only()
            self._last_account_balance = balance
            self._last_reconciliation_ok = False
            self._last_account_error = (
                f"Demo {asset} balance baseline reviewed. Run a full account check before resuming."
            )
            self.risk_manager.store.append_event("demo_asset_balance_reviewed", {
                "asset": asset, "operator_review": True, "entries_remain_paused": True,
                "positions_preserved": True,
            })
            return True, (
                f"{asset} balance recorded in the dashboard. Binance and positions are unchanged. "
                "Run a full account check next; entries remain paused and no order was sent."
            )
        except Exception as exc:
            logger.exception("Could not review Binance Demo balance difference (%s)", type(exc).__name__)
            return False, f"Balance review failed ({type(exc).__name__}). Trading remains paused; no order was sent."
        finally:
            self._cycle_lock.release()

    def protected_demo_partial_entry_review_symbol(self) -> str | None:
        symbol = self.risk_manager.protected_partial_entry_review_symbol()
        if symbol is None:
            return None
        config = self.config.exchange
        if (config.name == "binance" and config.paper_trading and config.paper_environment == "demo"
                and not self._simulated_wallet_active()):
            return symbol
        return None

    def protected_demo_fee_review_symbols(self) -> tuple[str, ...]:
        config = self.config.exchange
        if (config.name == "binance" and config.paper_trading and config.paper_environment == "demo"
                and not self._simulated_wallet_active()):
            return self.risk_manager.protected_fee_review_symbols()
        return ()

    def resume_entries(self, acknowledge_manual_halt: bool = False) -> tuple[bool, str]:
        """Resume a deliberate entry pause only after a fresh clean account reconciliation."""
        if not self._cycle_lock.acquire(timeout=10):
            return False, "The trading worker is busy. Wait for the current account check and try again."
        try:
            halt_reason = self.risk_manager._halt_reason
            operator_managed_positions_only = bool(self.risk_manager.open_positions) and all(
                getattr(position, "route", "") == "manual_operator"
                for position in self.risk_manager.open_positions.values()
            )
            reviewable_halt = (
                self.risk_manager._is_halted
                and self.risk_manager.is_reviewed_clear_halt(halt_reason)
            )
            allow_operator_managed_positions = reviewable_halt and operator_managed_positions_only
            partial_entry_symbol = (self.protected_demo_partial_entry_review_symbol()
                                    if acknowledge_manual_halt and reviewable_halt else None)
            fee_review_symbols = (self.protected_demo_fee_review_symbols()
                                  if acknowledge_manual_halt and reviewable_halt
                                  and RiskManager.is_protected_accounting_review_halt(halt_reason) else ())
            pending_unbaselined_stop = self._pending_unbaselined_stop_review()
            if self.risk_manager._is_halted and pending_unbaselined_stop:
                reviewable_halt = True
            if self.risk_manager.entry_mode() != "EXIT_ONLY" and not reviewable_halt:
                return False, "New entries are not paused."
            if acknowledge_manual_halt and reviewable_halt and (
                    (self.risk_manager.open_positions
                     and not (allow_operator_managed_positions or partial_entry_symbol or fee_review_symbols))
                    or self.risk_manager.store.unresolved_orders()):
                return False, "Manual recovery is blocked while positions or unresolved orders remain. Inspect the configured Demo account."
            review_options = {
                "allow_manual_review_rebaseline": bool(
                    acknowledge_manual_halt and reviewable_halt and not partial_entry_symbol and not fee_review_symbols
                ),
            }
            if partial_entry_symbol:
                review_options["require_protective_stop_for"] = partial_entry_symbol
            if fee_review_symbols:
                review_options["require_verified_stops"] = fee_review_symbols
            if not self._reconcile_exchange_state(**review_options):
                detail = self._last_account_error or self.risk_manager._halt_reason
                return False, f"Cannot resume: account reconciliation failed. {detail}"
            if partial_entry_symbol and self.protected_demo_partial_entry_review_symbol() != partial_entry_symbol:
                return False, "The Demo position or halt changed during reconciliation. Refresh and review the account again."
            if fee_review_symbols and self.protected_demo_fee_review_symbols() != fee_review_symbols:
                return False, "The Demo fee review or protected positions changed. Refresh and review again."
            rolling_rebase_equity = None
            if (acknowledge_manual_halt and reviewable_halt
                    and self.risk_manager._is_halted
                    and self.risk_manager.is_rolling_drawdown_halt(self.risk_manager._halt_reason)):
                try:
                    rolling_rebase_equity = float(self._bot_managed_equity())
                except Exception as exc:
                    return False, (
                        "Cannot rebase the rolling drawdown peak: account equity is "
                        f"unavailable ({type(exc).__name__})."
                    )
            if self.risk_manager._is_halted:
                if not (acknowledge_manual_halt and reviewable_halt):
                    return False, f"Cannot resume while a safety halt is active: {self.risk_manager._halt_reason}"
                if ((self.risk_manager.open_positions
                     and not (allow_operator_managed_positions or partial_entry_symbol or fee_review_symbols))
                        or self.risk_manager.store.unresolved_orders()):
                    return False, "Manual recovery is blocked while positions or unresolved orders remain. Inspect the Testnet account."
                if not self.risk_manager.acknowledge_manual_halt_review(
                        rolling_drawdown_rebase_equity=rolling_rebase_equity,
                        allow_operator_managed_positions=allow_operator_managed_positions,
                        verified_demo_partial_entry_symbol=partial_entry_symbol,
                        verified_demo_fee_review_symbols=fee_review_symbols):
                    return False, "The safety-halt review could not be saved; trading remains halted."
            self.risk_manager.store.write_state("entry_mode", "ACTIVE")
            self.risk_manager.store.append_event("mode_changed", {"mode": "ACTIVE", "source": "operator_resume"})
            return True, "Entries resumed after successful account reconciliation."
        except Exception as exc:
            self.risk_manager.halt("Resume request could not be saved; operator review required")
            logger.exception("Could not safely resume entries (%s)", type(exc).__name__)
            return False, "Resume could not be saved. Trading remains paused; inspect service logs."
        finally:
            self._cycle_lock.release()

    def clear_route_loss_halts(self) -> tuple[bool, str]:
        """Clear route-scoped consecutive-loss halts after operator review.

        Route halts block only new entries for one strategy route (uptrend or
        downtrend); the portfolio-wide halt, daily-loss, and rolling-drawdown
        controls are unaffected. Requires a clean reconciliation with no
        unresolved orders.
        """
        if not self._cycle_lock.acquire(timeout=10):
            return False, "The trading worker is busy. Wait for the current account check and try again."
        try:
            if self.risk_manager.store.unresolved_orders():
                return False, "Cannot clear a route halt while unresolved orders remain; reconcile them first."
            if not self._reconcile_exchange_state():
                detail = self._last_account_error or "account reconciliation failed"
                return False, f"Cannot clear a route halt: {detail}"
            if not self.risk_manager.clear_route_halts():
                return False, "No route-scoped loss halt is active."
            return True, "Route-scoped loss halts cleared after successful account reconciliation."
        except Exception as exc:
            logger.exception("Could not clear route loss halts (%s)", type(exc).__name__)
            return False, "Route halt review could not be saved."
        finally:
            self._cycle_lock.release()

    def run_testnet_smoke_trade(self) -> dict:
        """One-time <=10 USDT buy/sell routing check; this is not a strategy signal."""
        if not self.config.exchange.paper_trading or self.config.exchange.paper_environment != "testnet":
            raise RuntimeError("Smoke trades are available only on Binance Spot Testnet")
        if not self._cycle_lock.acquire(timeout=10):
            raise RuntimeError("Trading cycle is busy; retry after it finishes")
        try:
            if self.risk_manager._is_halted or self.risk_manager.entry_mode() != "ACTIVE":
                raise RuntimeError("Trading is halted or exit-only mode is active")
            if self.risk_manager.open_positions:
                raise RuntimeError("Close or reconcile existing bot positions before the smoke trade")
            if self.risk_manager.store.read_state("testnet_smoke_trade") is not None:
                raise RuntimeError("The one-time Testnet smoke trade was already attempted")
            if not self._reconcile_exchange_state():
                raise RuntimeError("Exchange reconciliation failed; no test order was sent")

            symbol = self.config.strategy.trading_pairs[0].strip()
            if not self.risk_manager.can_open_position(symbol, self.exchange.get_usdt_balance())[0]:
                raise RuntimeError("Risk controls currently block a new position")
            book = self.exchange.get_order_book(symbol)
            best_bid, best_ask = Decimal(str(book["bids"][0][0])), Decimal(str(book["asks"][0][0]))
            spread_bps = (best_ask - best_bid) / ((best_ask + best_bid) / 2) * Decimal(10000)
            if spread_bps > Decimal(str(self.config.max_spread_bps)):
                raise RuntimeError("Spread is above the configured entry limit")
            amount = Decimal(self.exchange.amount_to_precision(symbol, Decimal("10") / best_ask))
            limits = self.exchange.get_market_limits(symbol)
            cost = amount * best_ask
            if (amount <= 0 or cost > Decimal("10") or amount < Decimal(str(limits.get("min_amount") or 0)) or
                    cost < Decimal(str(limits.get("min_cost") or 0)) or not limits.get("active", True)):
                raise RuntimeError("A <=10 USDT test order does not satisfy the current exchange filters")
            visible = sum((Decimal(str(qty)) for price, qty in book["asks"]
                           if Decimal(str(price)) <= best_ask * (1 + Decimal(str(self.config.max_slippage_bps)) / 10000)), Decimal("0"))
            if visible < amount:
                raise RuntimeError("Insufficient visible ask depth within the configured slippage limit")

            marker = {"state": "started", "symbol": symbol, "notional_cap_usdt": "10"}
            self.risk_manager.store.write_state("testnet_smoke_trade", marker)
            buy, buy_client_id = self._submit_market_order(symbol, "buy", amount, "testnet-smoke-buy")
            if not self._confirmed_full_fill(buy, amount):
                self.risk_manager.halt("Testnet smoke buy was not confirmed fully filled")
                raise RuntimeError("Buy was not fully confirmed; account reconciliation is required")
            net_amount = self._net_base_filled(buy, symbol)
            fill_price = float(buy.get("average") or buy.get("price") or 0)
            if net_amount is None or not math.isfinite(fill_price) or fill_price <= 0:
                self.risk_manager.halt("Testnet smoke buy fee/fill data was incomplete")
                raise RuntimeError("Buy fill or fee details were incomplete")
            entry_fee_quote = self._resolve_fee_quote_cost(buy, symbol, fill_price)
            self.risk_manager.open_position(
                symbol, fill_price, float(net_amount), buy.get("id", ""),
                entry_fee_quote=(entry_fee_quote if entry_fee_quote is not None else 0.0),
            )
            if entry_fee_quote is None:
                # An unpriced entry commission must not be recorded as a clean
                # zero-fee round trip; mark the smoke accounting incomplete.
                self.risk_manager.mark_position_accounting_incomplete(symbol)
            if self.risk_manager._is_halted:
                raise RuntimeError("Bought position could not be persisted")
            if not self._place_and_persist_native_stop(symbol, buy.get("id", "")):
                raise RuntimeError("Bought position could not be protected by a confirmed Testnet stop")
            self.risk_manager.store.mark_order_applied(buy_client_id)

            # Remove the protective order only after the matching sell is
            # about to be submitted. If cancellation cannot be confirmed, do
            # not race a market sell against the still-open stop.
            if not self._cancel_exchange_stop(symbol):
                raise RuntimeError("Could not safely cancel the temporary stop before the Testnet sell")
            try:
                sell, sell_client_id = self._submit_market_order(symbol, "sell", net_amount, "testnet-smoke-sell")
            except Exception:
                safe_to_reprotect = self._sell_was_not_submitted(symbol, "testnet-smoke-sell")
                if safe_to_reprotect:
                    restored = self._place_and_persist_native_stop(
                        symbol, f"reprotect_{int(time.time()*1000)}",
                        fallback_sl=self.risk_manager.open_positions[symbol].stop_loss_price,
                        fallback_amount=net_amount,
                    )
                    self.risk_manager.halt(
                        "Testnet smoke sell was not submitted; "
                        f"protective stop {'restored' if restored else 'could not be restored; operator action required'}"
                    )
                else:
                    self.risk_manager.halt("Testnet smoke sell outcome is uncertain; do not duplicate the sell, reconcile immediately")
                raise
            if not self._confirmed_full_fill(sell, net_amount):
                if self._recover_terminal_partial_sell(symbol, sell, sell_client_id, net_amount):
                    raise RuntimeError("Partial Testnet sell was reconciled, re-protected, and halted for review")
                if sell is None or self._terminal_zero_fill(sell):
                    if sell is not None:
                        self.risk_manager.store.mark_order_applied(sell_client_id)
                    restored = self._place_and_persist_native_stop(
                        symbol, f"reprotect_{int(time.time()*1000)}",
                        fallback_sl=self.risk_manager.open_positions[symbol].stop_loss_price,
                        fallback_amount=net_amount,
                    )
                    self.risk_manager.halt(
                        "Testnet smoke sell failed; "
                        f"protective stop {'restored' if restored else 'could not be restored; operator action required'}"
                    )
                elif isinstance(sell, dict) and str(sell.get("status", "")).lower() in {"closed", "canceled", "rejected", "expired"}:
                    self.risk_manager.halt("Testnet smoke sell partial fill could not be reconciled; protective order was not duplicated")
                else:
                    self.risk_manager.halt("Testnet smoke sell outcome remains open or uncertain; manual reconciliation required")
                self.risk_manager.halt("Testnet smoke sell was not confirmed fully filled; position remains tracked")
                raise RuntimeError("Sell was not fully confirmed; use the emergency stop and reconcile")
            sell_price = float(sell.get("average") or sell.get("price") or 0)
            if not math.isfinite(sell_price) or sell_price <= 0:
                self.risk_manager.halt("Testnet smoke sell returned invalid fill details")
                raise RuntimeError("Sell fill details were invalid")
            exit_fee_quote = self._resolve_fee_quote_cost(sell, symbol, sell_price)
            record = self.risk_manager.close_position(
                symbol, sell_price, "Testnet order-path smoke check", fee_cost=exit_fee_quote,
            )
            if not record:
                raise RuntimeError("Closed-position state could not be persisted")
            self.risk_manager.store.mark_order_applied(sell_client_id)
            result = {
                "state": "complete", "symbol": symbol,
                "buy_order_id": str(buy.get("id", "")),
                "sell_order_id": str(sell.get("id", "")),
                "buy_price": fill_price, "sell_price": sell_price,
                "amount": str(net_amount),
                "entry_fee_quote": entry_fee_quote,
                "exit_fee_quote": exit_fee_quote,
                "accounting_complete": bool(record.accounting_complete),
                "pnl_net_fees": record.pnl,
            }
            self.risk_manager.store.write_state("testnet_smoke_trade", result)
            # Smoke orders validate exchange order handling, not the trading
            # strategy. Keep them out of strategy P&L/history, but make the
            # completed round-trip visible in the dashboard activity log.
            try:
                self.risk_manager.store.append_event("testnet_smoke_trade_completed", {
                    "symbol": symbol,
                    "amount": str(net_amount),
                    "buy_price": fill_price,
                    "sell_price": sell_price,
                    "entry_fee_quote": entry_fee_quote,
                    "exit_fee_quote": exit_fee_quote,
                    "accounting_complete": bool(record.accounting_complete),
                    "pnl_net_fees": record.pnl,
                    "recovered_from_saved_result": False,
                })
            except Exception:
                logger.exception("Testnet smoke trade completed but its activity event could not be saved")
            return result
        finally:
            self._cycle_lock.release()

    def _enforce_equity_circuit_breakers(self) -> None:
        """Enforce local daily-loss / rolling-drawdown halt checks.

        These value bot-managed equity from cached cash plus positions marked at
        current ticker prices. They never place an order and may only HALT (never
        clear a halt, since a legacy-equity halt clear requires a reconciled
        account). Safe to run even when exchange reconciliation has failed, so
        loss limits keep firing during an outage instead of being skipped.
        """
        try:
            equity = self._bot_managed_equity()
            if not self.risk_manager.monitor_equity(
                float(equity), account_reconciled=self._last_reconciliation_ok
            ):
                logger.error("Equity risk circuit breaker is active: %s", self.risk_manager._halt_reason)
            elif self._last_reconciliation_ok and getattr(self.config.strategy, "name", "") == "wide_swings":
                wide_swings.record_drawdown(self.risk_manager,float(equity))
        except Exception:
            # If exchange reconciliation already stopped trading, preserve that
            # actionable root cause instead of replacing it with this secondary
            # failure. The safety latch remains active in either case.
            if self._last_reconciliation_ok or not self.risk_manager._is_halted:
                self.risk_manager.halt("Account equity valuation failed; operator review required")
            logger.exception("Equity valuation failed; new orders blocked")

    def run_cycle(self) -> bool:
        """Run one serialized, validated risk-monitoring and strategy cycle."""
        if not self._cycle_lock.acquire(blocking=False):
            logger.warning("Trading cycle skipped because another cycle is still running")
            return False
        try:
            errors = self.config.validate()
            if errors:
                logger.error("Trading cycle blocked by configuration errors: %s", "; ".join(errors))
                return False

            self._cycle_count += 1
            if not self._reconcile_exchange_state():
                # Reconciliation blocks all order activity, but the local loss-limit
                # circuit breakers must still run so drawdown limits are enforced
                # during an outage rather than skipped until the next clean cycle.
                self._enforce_equity_circuit_breakers()
                return False
            self._enforce_equity_circuit_breakers()
            try:
                self.check_stop_loss_take_profit()
            except Exception:
                self.risk_manager.halt("Position monitoring failed; operator reconciliation required")
                logger.exception("Position monitoring failed; skipping new entries this cycle")
                return False
            if self.risk_manager._is_halted:
                logger.error("Trading halted during position monitoring: %s", self.risk_manager._halt_reason)
                return False

            analysis_failed = False
            pairs = self.config.strategy.trading_pairs
            if getattr(self.config.strategy, "name", "") == "wide_swings":
                if not self._verified_demo_mode():
                    logger.error("Wide Swings requires Binance Spot Demo")
                    return False
                try:
                    pairs = self.strategy.prepare(self.exchange)
                except Exception as exc:
                    self.last_signals = {}
                    logger.error("Wide Swings data unavailable (%s). Entries skipped.",type(exc).__name__)
                    return False
            for configured_symbol in pairs:
                if self.risk_manager._is_halted:
                    logger.error("Remaining symbols skipped because trading is halted: %s", self.risk_manager._halt_reason)
                    break
                symbol = configured_symbol.strip()
                if not symbol:
                    continue
                try:
                    self.analyze_market(symbol)
                except Exception as exc:
                    analysis_failed = True
                    error_type = type(exc).__name__
                    if self._analysis_error_states.get(symbol) != error_type:
                        try:
                            self.risk_manager.store.append_event("analysis_error", {
                                "symbol": symbol, "error_type": error_type,
                            })
                        except Exception:
                            logger.exception("Could not record analysis error for %s", symbol)
                    self._analysis_error_states[symbol] = error_type
                    logger.exception("Error analyzing %s", symbol)

            if self.risk_manager.open_positions or self._cycle_count % 5 == 0:
                self.print_status()
            # Keep evaluating other independent pairs after a symbol-specific
            # failure, but never advertise the whole cycle as healthy. The
            # dashboard readiness monitor uses this result to distinguish a
            # live worker from a fully completed market pass.
            return not analysis_failed
        finally:
            self._cycle_lock.release()

    def run(self, interval_seconds: int = 60):
        """Main continuous bot loop."""
        if interval_seconds < 1:
            raise ValueError("interval_seconds must be a positive integer")
        self.config.display()
        errors = self.config.validate()
        if errors:
            logger.error("Configuration errors:")
            for err in errors:
                logger.error("  ❌ %s", err)
            return

        self.is_running = True
        logger.info("🤖 Bot running...")
        logger.info("Strategy: %s", self.config.strategy.name)
        logger.info("Pairs: %s", ", ".join(self.config.strategy.trading_pairs))
        logger.info("Timeframe: %s", self.config.strategy.timeframe)
        logger.info("Loop interval: %ss", interval_seconds)

        try:
            while self.is_running:
                cycle_start = time.time()
                self.run_cycle()
                sleep_time = max(0, interval_seconds - (time.time() - cycle_start))
                if sleep_time:
                    time.sleep(sleep_time)
        except KeyboardInterrupt:
            logger.info("\n🛑 Bot stopped by user (Ctrl+C)")
        finally:
            self.is_running = False
            self._shutdown()

    def run_once(self):
        """Run a single serialized analysis cycle."""
        self.config.display()
        if self.run_cycle():
            self.print_status()
            self.risk_manager.display_performance()

    def _shutdown(self):
        """Clean shutdown — display final stats."""
        logger.info("\n📊 Final Performance Report:")
        self.risk_manager.display_performance()

        if self.risk_manager.open_positions:
            logger.warning(
                f"⚠️  You have {len(self.risk_manager.open_positions)} "
                f"persisted open positions in data/open_positions.json."
            )
            for symbol, pos in self.risk_manager.open_positions.items():
                logger.warning(
                    f"    {symbol}: {pos.amount:.6f} entered at ${pos.entry_price:,.2f}"
                )
