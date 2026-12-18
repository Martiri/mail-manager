"""Telegram Bot Client, Notifier Engine, and Resilience Layer (@Maiil78_bot).

Implements lightweight httpx-based Telegram client with:
- Strict chat_id validation against settings.TELEGRAM_CHAT_ID (234474143)
- Automatic HTTP 429 rate limit backoff (retry_after)
- HTML parse error fallback (retry without parse_mode on HTTP 400 "can't parse entities")
- Network error retry with exponential backoff
- Sensitive bot token redaction from URLs and error logs
- Support for hermetic testing via httpx.MockTransport
- TelegramNotifier facade for immediate alerts, digest reports, and category proposals
"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import time
from typing import Any, Optional

import httpx

from mail_manager.ai.models import (
    EmailClassificationResult,
    EmergingPatternProposal,
)
from mail_manager.core.config import Settings, get_settings
from mail_manager.core.security import SecurityError
from mail_manager.gmail.models import EmailMessage

logger = logging.getLogger("mail_manager.telegram.bot")


# =====================================================================
# EXCEPTION HIERARCHY
# =====================================================================

class TelegramError(Exception):
    """Base exception for Telegram Bot operations."""
    pass


class UnauthorizedChatIdError(TelegramError, SecurityError, ValueError):
    """Raised when an operation targets or originates from an unauthorized chat ID."""
    pass


class TelegramApiError(TelegramError):
    """Raised when the Telegram Bot API returns an error response."""

    def __init__(
        self,
        message: str,
        status_code: Optional[int] = None,
        response_data: Optional[dict[str, Any]] = None,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.response_data = response_data or {}


class TelegramRateLimitError(TelegramApiError):
    """Raised when Telegram HTTP 429 rate limit retries are exhausted."""

    def __init__(self, retry_after: float, message: Optional[str] = None):
        msg = message or f"Telegram rate limit exceeded. Retry after {retry_after:.1f}s."
        super().__init__(msg, status_code=429)
        self.retry_after = retry_after


# =====================================================================
# SECURITY & SANITIZATION HELPERS
# =====================================================================

def validate_chat_id(chat_id: int | str, authorized_chat_id: int) -> int:
    """Strictly validates target chat_id against the authorized chat ID.

    Args:
        chat_id: Target chat ID provided to client.
        authorized_chat_id: The expected authorized chat ID (from settings.TELEGRAM_CHAT_ID).

    Returns:
        The validated integer chat ID.

    Raises:
        UnauthorizedChatIdError: If chat_id cannot be converted to int or does not match authorized_chat_id.
    """
    try:
        cid = int(chat_id)
    except (ValueError, TypeError) as err:
        raise UnauthorizedChatIdError(
            f"Invalid Telegram chat ID format: '{chat_id}'. Chat ID must be an integer."
        ) from err

    if cid != authorized_chat_id:
        logger.error(
            "SECURITY VIOLATION: Attempted Telegram communication with unauthorized chat ID %s! "
            "Authorized chat ID is %s.",
            cid,
            authorized_chat_id,
        )
        raise UnauthorizedChatIdError(
            f"Security violation: chat ID {cid} is unauthorized. Expected {authorized_chat_id}."
        )
    return cid


def mask_token(text_or_url: str, token: str) -> str:
    """Masks secret Telegram bot token in URLs, exceptions, and log messages."""
    if not token:
        return text_or_url
    return text_or_url.replace(token, "[BOT_TOKEN_REDACTED]")


# =====================================================================
# TELEGRAM BOT CLIENT (HTTPX TRANSPORT LAYER)
# =====================================================================

class TelegramBotClient:
    """Lightweight, resilient HTTP client for the Telegram Bot API.

    Features:
    - Pure httpx client with connection pooling and timeouts.
    - Strict chat ID authorization gate.
    - Automatic HTTP 429 backoff parsing 'parameters.retry_after'.
    - Network timeout retries with exponential backoff.
    - Automatic fallback for HTML entity parse errors (HTTP 400).
    - Dry-run simulation mode.
    - Support for pluggable httpx transport for hermetic testing.
    """

    def __init__(
        self,
        token: Optional[str] = None,
        authorized_chat_id: Optional[int] = None,
        dry_run: Optional[bool] = None,
        timeout: float = 15.0,
        max_retries: int = 3,
        transport: Optional[httpx.BaseTransport] = None,
    ):
        if token is None or authorized_chat_id is None or dry_run is None:
            try:
                settings = get_settings()
                if token is None:
                    token = settings.TELEGRAM_BOT_TOKEN
                if authorized_chat_id is None:
                    authorized_chat_id = settings.TELEGRAM_CHAT_ID
                if dry_run is None:
                    dry_run = settings.DRY_RUN
            except Exception:
                token = token or ""
                authorized_chat_id = authorized_chat_id or 234474143
                dry_run = dry_run if dry_run is not None else False

        self.token = token
        self.authorized_chat_id = int(authorized_chat_id)
        self.dry_run = bool(dry_run)
        self.timeout = timeout
        self.max_retries = max_retries
        self._transport = transport
        self.api_base_url = f"https://api.telegram.org/bot{self.token}"
        self._client: Optional[httpx.Client] = None

    def _get_client(self) -> httpx.Client:
        """Lazily creates or reuses persistent httpx.Client."""
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)
        if self._client is None or self._client.is_closed:
            limits = httpx.Limits(
                max_keepalive_connections=5,
                max_connections=10,
                keepalive_expiry=30.0,
            )
            client_timeout = httpx.Timeout(
                connect=5.0,
                read=self.timeout,
                write=5.0,
                pool=5.0,
            )
            self._client = httpx.Client(
                limits=limits,
                timeout=client_timeout,
                transport=self._transport,
            )
        return self._client

    def close(self) -> None:
        """Closes underlying httpx connection pool."""
        if self._client is not None and not self._client.is_closed:
            self._client.close()

    def __enter__(self) -> TelegramBotClient:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def _post_request(self, endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Posts payload to Telegram endpoint with retries, 429 backoff, and HTML fallback."""
        url = f"{self.api_base_url}/{endpoint}"
        clean_url = mask_token(url, self.token)
        client = self._get_client()

        attempt = 0
        while attempt <= self.max_retries:
            attempt += 1
            try:
                response = client.post(url, json=payload)

                # 1. HTTP 429 Rate Limit Handling
                if response.status_code == 429:
                    try:
                        err_json = response.json()
                    except Exception:
                        err_json = {}
                    params = (err_json.get("parameters") if isinstance(err_json, dict) else None) or {}
                    raw_ra = params.get("retry_after") if isinstance(params, dict) else None
                    try:
                        retry_after = max(0.0, float(raw_ra if raw_ra is not None else 1.0))
                    except (TypeError, ValueError):
                        retry_after = 1.0
                    if attempt <= self.max_retries:
                        sleep_sec = max(0.0, min(retry_after + 0.2, 60.0))
                        logger.warning(
                            "Telegram HTTP 429 rate limit at %s. Sleeping %.2fs (attempt %d/%d).",
                            clean_url,
                            sleep_sec,
                            attempt,
                            self.max_retries,
                        )
                        time.sleep(sleep_sec)
                        continue
                    else:
                        logger.error(
                            "Telegram HTTP 429 rate limit: exhausted %d retries.",
                            self.max_retries,
                        )
                        raise TelegramRateLimitError(retry_after=retry_after)

                # 2. HTTP 400 Bad Request with HTML parsing error
                if response.status_code == 400 and payload.get("parse_mode") == "HTML":
                    resp_text = response.text
                    if "can't parse entities" in resp_text.lower():
                        logger.warning(
                            "Telegram API rejected HTML entities: '%s'. Retrying payload without HTML parse_mode...",
                            mask_token(resp_text, self.token),
                        )
                        fallback_payload = dict(payload)
                        fallback_payload.pop("parse_mode", None)
                        fb_resp = client.post(url, json=fallback_payload)
                        if fb_resp.is_success:
                            fb_data = fb_resp.json()
                            if not fb_data.get("ok"):
                                masked_fb = mask_token(str(fb_data), self.token)
                                raise TelegramApiError(
                                    f"Telegram API response not ok: {masked_fb}",
                                    response_data=fb_data,
                                )
                            return fb_data

                # 3. Non-200 Error Handling
                if not response.is_success:
                    try:
                        resp_data = response.json()
                    except Exception:
                        resp_data = {"raw": response.text}
                    masked_err = mask_token(str(resp_data), self.token)
                    if response.status_code == 409:
                        logger.warning(
                            "Telegram API returned 409 Conflict at %s (concurrent instance polling): %s",
                            clean_url,
                            masked_err,
                        )
                    else:
                        logger.error(
                            "Telegram API returned %d at %s: %s",
                            response.status_code,
                            clean_url,
                            masked_err,
                        )
                    raise TelegramApiError(
                        f"Telegram API error {response.status_code}: {masked_err}",
                        status_code=response.status_code,
                        response_data=resp_data,
                    )

                data = response.json()
                if not data.get("ok"):
                    masked_data = mask_token(str(data), self.token)
                    logger.error("Telegram API response ok=false: %s", masked_data)
                    raise TelegramApiError(
                        f"Telegram API response not ok: {masked_data}",
                        response_data=data,
                    )

                return data

            except (httpx.ConnectTimeout, httpx.ReadTimeout, httpx.ConnectError, httpx.NetworkError) as net_err:
                masked_net_err = mask_token(str(net_err), self.token)
                if attempt <= self.max_retries:
                    backoff_sec = (2 ** (attempt - 1)) * 0.5
                    logger.warning(
                        "Telegram network error (%s) at %s. Retrying in %.2fs (attempt %d/%d)...",
                        type(net_err).__name__,
                        clean_url,
                        backoff_sec,
                        attempt,
                        self.max_retries,
                    )
                    time.sleep(backoff_sec)
                    continue
                logger.error("Telegram network connection failed after %d retries: %s", self.max_retries, masked_net_err)
                raise TelegramApiError(f"Telegram network error: {masked_net_err}") from net_err

        raise TelegramApiError("Telegram request exhausted retries without response.")

    def send_message(
        self,
        text: str,
        chat_id: Optional[int | str] = None,
        parse_mode: Optional[str] = "HTML",
        reply_markup: Optional[dict[str, Any]] = None,
        disable_web_page_preview: bool = True,
    ) -> dict[str, Any]:
        """Sends a text message to Telegram with strict chat ID verification.

        Args:
            text: Message body (formatted HTML or plaintext).
            chat_id: Target chat ID. Defaults to self.authorized_chat_id.
            parse_mode: Formatting mode ('HTML', 'MarkdownV2', or None).
            reply_markup: Optional inline keyboard markup dict.
            disable_web_page_preview: Whether to disable URL preview cards.

        Returns:
            Telegram API response dictionary (or mock dictionary in dry-run mode).
        """
        target_chat_id = validate_chat_id(
            chat_id if chat_id is not None else self.authorized_chat_id,
            self.authorized_chat_id,
        )

        if self.dry_run:
            logger.info(
                "[DRY-RUN] Telegram sendMessage to chat_id=%s (%d chars): %s",
                target_chat_id,
                len(text),
                text[:100].replace("\n", " "),
            )
            return {
                "ok": True,
                "result": {
                    "message_id": 999999,
                    "chat": {"id": target_chat_id},
                    "date": int(time.time()),
                    "text": text,
                },
                "dry_run": True,
            }

        payload: dict[str, Any] = {
            "chat_id": target_chat_id,
            "text": text,
            "disable_web_page_preview": disable_web_page_preview,
        }
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup

        return self._post_request("sendMessage", payload)

    def send_message_chunked(
        self,
        text: str,
        chat_id: Optional[int | str] = None,
        parse_mode: Optional[str] = "HTML",
        reply_markup: Optional[dict[str, Any]] = None,
        max_chunk_chars: int = 4000,
        delay_between_chunks: float = 0.5,
    ) -> list[dict[str, Any]]:
        """Sends long text split across multiple Telegram messages observing the character limit."""
        try:
            from mail_manager.telegram.formatter import split_message_chunks
            chunks = split_message_chunks(text, max_chars=max_chunk_chars)
        except ImportError:
            chunks = [text[i:i + max_chunk_chars] for i in range(0, len(text), max_chunk_chars)] or [""]

        responses: list[dict[str, Any]] = []
        total = len(chunks)
        for idx, chunk in enumerate(chunks):
            # Attach reply_markup only to the final chunk
            chunk_markup = reply_markup if (idx == total - 1) else None
            res = self.send_message(
                text=chunk,
                chat_id=chat_id,
                parse_mode=parse_mode,
                reply_markup=chunk_markup,
            )
            responses.append(res)
            if idx < total - 1 and not self.dry_run and delay_between_chunks > 0:
                time.sleep(delay_between_chunks)

        return responses

    def get_me(self) -> dict[str, Any]:
        """Retrieves basic information about the bot (@Maiil78_bot)."""
        if self.dry_run:
            return {
                "ok": True,
                "result": {
                    "id": 123456789,
                    "is_bot": True,
                    "first_name": "Mail Assistant",
                    "username": "Maiil78_bot",
                },
                "dry_run": True,
            }
        return self._post_request("getMe", {})

    def answer_callback_query(
        self,
        callback_query_id: str,
        text: Optional[str] = None,
        show_alert: bool = False,
        cache_time: int = 0,
    ) -> bool:
        """Answers an inline button callback query to acknowledge user interaction."""
        if self.dry_run:
            logger.info("[DRY-RUN] answerCallbackQuery id=%s text=%s", callback_query_id, text)
            return True

        payload: dict[str, Any] = {
            "callback_query_id": callback_query_id,
            "show_alert": show_alert,
            "cache_time": cache_time,
        }
        if text:
            payload["text"] = text

        res = self._post_request("answerCallbackQuery", payload)
        return bool(res.get("ok"))

    def edit_message_text(
        self,
        text: str,
        message_id: int,
        chat_id: Optional[int | str] = None,
        parse_mode: Optional[str] = "HTML",
        reply_markup: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Edits text of an existing message (e.g. after category approval/rejection)."""
        target_chat_id = validate_chat_id(
            chat_id if chat_id is not None else self.authorized_chat_id,
            self.authorized_chat_id,
        )
        if self.dry_run:
            logger.info("[DRY-RUN] editMessageText chat=%s msg=%d", target_chat_id, message_id)
            return {"ok": True, "dry_run": True}

        payload: dict[str, Any] = {
            "chat_id": target_chat_id,
            "message_id": message_id,
            "text": text,
        }
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup

        return self._post_request("editMessageText", payload)

    def edit_message_reply_markup(
        self,
        message_id: int,
        chat_id: Optional[int | str] = None,
        reply_markup: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Edits inline keyboard markup of an existing message (e.g. to remove buttons)."""
        target_chat_id = validate_chat_id(
            chat_id if chat_id is not None else self.authorized_chat_id,
            self.authorized_chat_id,
        )
        if self.dry_run:
            logger.info("[DRY-RUN] editMessageReplyMarkup chat=%s msg=%d", target_chat_id, message_id)
            return {"ok": True, "dry_run": True}

        payload: dict[str, Any] = {
            "chat_id": target_chat_id,
            "message_id": message_id,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup

        return self._post_request("editMessageReplyMarkup", payload)

    def test_ping(self) -> bool:
        """Verifies bot connectivity and reachability by sending a test message to Francesco."""
        if self.dry_run:
            logger.info("[DRY-RUN] Telegram connectivity ping succeeded (simulated).")
            return True

        try:
            # 1. Verify credentials via getMe
            me_resp = self.get_me()
            bot_username = me_resp.get("result", {}).get("username", "Maiil78_bot")

            # 2. Send ping alert to authorized chat ID
            now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
            ping_text = (
                "🏓 <b>Mail Manager — Telegram Connectivity Test</b>\n\n"
                f"✅ Connessione con <b>@{bot_username}</b> verificata con successo!\n"
                f"👤 Destinatario autorizzato: <b>Francesco Martiri</b> (Chat ID: <code>{self.authorized_chat_id}</code>)\n"
                f"🕒 Timestamp: <code>{now_str}</code>\n"
                "🚀 Sistema pronto per il monitoraggio serverless della casella Gmail."
            )
            res = self.send_message(text=ping_text, parse_mode="HTML")
            return bool(res.get("ok"))
        except Exception as err:
            logger.error("Telegram connectivity ping failed: %s", err)
            return False


# =====================================================================
# TELEGRAM NOTIFIER (DOMAIN FACADE)
# =====================================================================

class TelegramNotifier:
    """High-level domain notification interface for Gmail events and summaries."""

    def __init__(
        self,
        bot_client: Optional[TelegramBotClient] = None,
        settings: Optional[Settings] = None,
    ):
        try:
            self.settings = settings or get_settings()
        except Exception:
            self.settings = None

        if bot_client is not None:
            self.client = bot_client
        else:
            token = getattr(self.settings, "TELEGRAM_BOT_TOKEN", None)
            chat_id = getattr(self.settings, "TELEGRAM_CHAT_ID", None)
            dry_run = getattr(self.settings, "DRY_RUN", None)
            self.client = TelegramBotClient(
                token=token,
                authorized_chat_id=chat_id,
                dry_run=dry_run,
            )

    def send_immediate_alert(
        self,
        email: EmailMessage,
        classification: EmailClassificationResult,
    ) -> bool:
        """Sends an immediate real-time alert for personal emails."""
        try:
            from mail_manager.telegram.formatter import (
                build_personal_alert_keyboard,
                format_personal_alert,
            )
            text = format_personal_alert(email, classification)
            keyboard = build_personal_alert_keyboard(email.id) if email.id else None
        except (ImportError, Exception):
            text = (
                "📬 <b>Nuova Comunicazione Personale</b>\n\n"
                f"👤 <b>Da:</b> {email.sender}\n"
                f"📌 <b>Oggetto:</b> {email.subject}\n"
                f"📝 <b>Sintesi AI:</b> {classification.summary}\n"
            )
            keyboard = None

        responses = self.client.send_message_chunked(text, parse_mode="HTML", reply_markup=keyboard)
        return all(r.get("ok", False) for r in responses)

    def send_digest_report(
        self,
        stats: Any,
        personal_summaries: list[dict[str, Any]],
        transactional_summaries: list[dict[str, Any]],
        proposals: list[EmergingPatternProposal],
        digest_type: str = "standard",
        discount_items: Optional[list[dict[str, Any]]] = None,
        auto_read_items: Optional[list[dict[str, Any]]] = None,
    ) -> bool:
        """Sends scheduled digest report summarizing email metrics and highlights."""
        try:
            from mail_manager.telegram.formatter import (
                build_report_keyboard,
                format_digest_report,
            )
            text = format_digest_report(
                stats=stats,
                personal_items=personal_summaries,
                transactional_items=transactional_summaries,
                proposals=proposals,
                digest_type=digest_type,
                discount_items=discount_items,
                auto_read_items=auto_read_items,
            )
            keyboard = build_report_keyboard()
        except (ImportError, Exception):
            p_count = getattr(stats, "promotions_neutralized", 0)
            text = (
                "📊 <b>Riepilogo Posta Elettronica — Ultimo Periodo</b>\n\n"
                f"🧹 <b>Promozioni neutralizzate:</b> {p_count}\n"
                f"👤 <b>Comunicazioni personali:</b> {len(personal_summaries)}\n"
                f"🔔 <b>Notifiche di servizio:</b> {len(transactional_summaries)}\n"
            )
            keyboard = None

        responses = self.client.send_message_chunked(text, parse_mode="HTML", reply_markup=keyboard)
        return all(r.get("ok", False) for r in responses)

    def send_weekly_promotions_summary(
        self,
        items: Optional[list[dict[str, Any]]] = None,
    ) -> bool:
        """Sends the ultra-compact weekly promotions recap (max 10 lines)."""
        try:
            from mail_manager.telegram.formatter import format_weekly_promotions_summary
            text = format_weekly_promotions_summary(items)
        except Exception as err:
            logger.warning("Error formatting weekly promotions summary: %s", err)
            text = (
                "━━━━━━━━━━━━━━━━━━━━\n"
                "🏷️ <b>RECAP SETTIMANALE PROMO &amp; COMMERCIALI</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "<i>Tutte le relative email restano archiviate nell'etichetta dedicata.</i>"
            )
        responses = self.client.send_message_chunked(text, parse_mode="HTML")
        return all(r.get("ok", False) for r in responses)

    def send_category_proposal(
        self,
        proposal: EmergingPatternProposal | Any,
    ) -> bool:
        """Sends an emerging category proposal with inline approval buttons."""
        slug = getattr(proposal, "category_slug", "custom_category")
        label = getattr(proposal, "proposed_label_name", slug)
        desc = getattr(proposal, "description", "")

        try:
            from mail_manager.telegram.formatter import format_category_proposal
            text = format_category_proposal(proposal)
        except (ImportError, Exception):
            text = (
                "💡 <b>Nuova Categoria Rilevata</b>\n\n"
                f"🏷 <b>Nome proposto:</b> {label}\n"
                f"📝 <b>Descrizione:</b> {desc}\n\n"
                "Desideri creare questa etichetta su Gmail?"
            )

        try:
            from mail_manager.telegram.callback import build_category_approval_keyboard
            keyboard = build_category_approval_keyboard(slug)
        except (ImportError, Exception):
            keyboard = {
                "inline_keyboard": [
                    [
                        {"text": "✅ Approva", "callback_data": f"cat:app:{slug}"},
                        {"text": "❌ Rifiuta", "callback_data": f"cat:rej:{slug}"},
                    ]
                ]
            }

        res = self.client.send_message(
            text=text,
            parse_mode="HTML",
            reply_markup=keyboard,
        )
        return bool(res.get("ok"))

    def test_ping(self) -> bool:
        """Executes connectivity ping."""
        return self.client.test_ping()


# =====================================================================
# CLI UTILITIES
# =====================================================================

def ping_telegram_connection() -> bool:
    """Verifies Telegram Bot connectivity and sends a test message to authorized chat."""
    client = TelegramBotClient()
    return client.test_ping()


def ping_telegram_command() -> int:
    """CLI runner function for --ping-telegram. Returns 0 on success, 1 on error."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    print("Testing Telegram Bot connectivity for @Maiil78_bot...")
    try:
        client = TelegramBotClient()
        success = client.test_ping()
        if success:
            print("✅ Telegram connectivity ping successful! Check your Telegram chat.")
            return 0
        else:
            print("❌ Telegram connectivity ping failed.")
            return 1
    except Exception as exc:
        print(f"❌ Error during Telegram ping: {exc}")
        return 1
