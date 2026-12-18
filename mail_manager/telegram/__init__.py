"""Telegram Notification and Bot Interaction Subsystem (@Maiil78_bot).

Provides:
- Lightweight httpx-based TelegramBotClient and high-level TelegramNotifier.
- Sanitized HTML formatting and safe 4000-character chunking with tag balancing.
- Interactive category proposal keyboard and callback query processing.
- Connectivity verification ping functions.
"""

from mail_manager.telegram.bot import (
    TelegramApiError,
    TelegramBotClient,
    TelegramError,
    TelegramNotifier,
    TelegramRateLimitError,
    UnauthorizedChatIdError,
    mask_token,
    ping_telegram_command,
    ping_telegram_connection,
    validate_chat_id,
)
from mail_manager.telegram.callback import (
    ACTION_APPROVE,
    ACTION_REJECT,
    MAX_CALLBACK_DATA_BYTES,
    CallbackQueryResult,
    build_category_approval_keyboard,
    build_category_approval_keyboard_from_request,
    decode_callback_data,
    encode_callback_data,
    handle_callback_query,
    process_telegram_callback_update,
    resolve_slug,
    verify_callback_user,
)
from mail_manager.telegram.formatter import (
    escape_html,
    format_category_proposal,
    format_datetime_rome,
    format_digest_report,
    format_personal_alert,
    format_sender,
    split_message_chunks,
)

__all__ = [
    # Bot & Client
    "TelegramBotClient",
    "TelegramNotifier",
    "TelegramError",
    "TelegramApiError",
    "TelegramRateLimitError",
    "UnauthorizedChatIdError",
    "validate_chat_id",
    "mask_token",
    "ping_telegram_command",
    "ping_telegram_connection",
    # Formatter
    "escape_html",
    "format_sender",
    "format_datetime_rome",
    "format_personal_alert",
    "format_digest_report",
    "format_category_proposal",
    "split_message_chunks",
    # Callback
    "ACTION_APPROVE",
    "ACTION_REJECT",
    "MAX_CALLBACK_DATA_BYTES",
    "CallbackQueryResult",
    "build_category_approval_keyboard",
    "build_category_approval_keyboard_from_request",
    "encode_callback_data",
    "decode_callback_data",
    "handle_callback_query",
    "process_telegram_callback_update",
    "resolve_slug",
    "verify_callback_user",
]
