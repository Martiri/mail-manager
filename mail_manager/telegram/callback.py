"""Interactive Telegram Category Approval Flow and Callback Query Handler.

Enforces strict Human-in-the-Loop constraints (Requirement R2, R3):
- Constructs Telegram InlineKeyboardMarkup with Approve and Reject buttons.
- Enforces strict Telegram 64-byte callback_data limits with SHA-256 hash fallback.
- Security gate: rejects unauthorized users (user_id != settings.TELEGRAM_CHAT_ID).
- Interacts with CategoryDiscoveryTracker to approve or reject categories.
- Answers Telegram callback queries via answerCallbackQuery to dismiss spinners.
"""

from __future__ import annotations

import hashlib
import logging
from typing import Any, Dict, Optional, Tuple

from pydantic import BaseModel

from mail_manager.ai.discovery import CategoryApprovalRequest, CategoryDiscoveryTracker
from mail_manager.core.config import get_settings
from mail_manager.core.security import SecurityError

logger = logging.getLogger("mail_manager.telegram.callback")

# Telegram Bot API limits
MAX_CALLBACK_DATA_BYTES: int = 64
CALLBACK_PREFIX: str = "cat:"
ACTION_APPROVE: str = "app"
ACTION_REJECT: str = "rej"
HASH_PREFIX: str = "h:"
HASH_TOKEN_LEN: int = 24  # 96 bits of entropy
MAX_DIRECT_SLUG_BYTES: int = 56


class CallbackQueryResult(BaseModel):
    """Result of handling a Telegram callback query."""

    success: bool
    action: str
    category_slug: str
    message: str
    toast_text: str
    resolved_label_name: Optional[str] = None


def encode_callback_data(action: str, category_slug: str) -> str:
    """Encodes action and category slug into a Telegram-compliant callback_data string (<= 64 bytes).

    Direct format:  cat:<action>:<slug>          (if <= 64 bytes in UTF-8)
    Hashed format:  cat:<action>:h:<sha256[:24]> (if direct format > 64 bytes)
    """
    clean_action = action.strip().lower()
    if clean_action in ("approve", "app"):
        norm_action = ACTION_APPROVE
    elif clean_action in ("reject", "rej"):
        norm_action = ACTION_REJECT
    else:
        raise ValueError(f"Unsupported callback action: '{action}'. Expected 'app' or 'rej'.")

    clean_slug = category_slug.strip().lower()
    if not clean_slug:
        raise ValueError("category_slug cannot be empty.")

    candidate = f"{CALLBACK_PREFIX}{norm_action}:{clean_slug}"
    candidate_bytes = candidate.encode("utf-8")

    # If fits and doesn't collide with reserved hash prefix
    if len(candidate_bytes) <= MAX_CALLBACK_DATA_BYTES and not clean_slug.startswith(HASH_PREFIX):
        return candidate

    # Hashed fallback
    hash_token = hashlib.sha256(clean_slug.encode("utf-8")).hexdigest()[:HASH_TOKEN_LEN]
    hashed_candidate = f"{CALLBACK_PREFIX}{norm_action}:{HASH_PREFIX}{hash_token}"
    assert len(hashed_candidate.encode("utf-8")) <= MAX_CALLBACK_DATA_BYTES
    return hashed_candidate


def decode_callback_data(callback_data: str) -> Tuple[str, str, bool]:
    """Decodes raw callback_data string into (action, slug_or_hash, is_hashed).

    Raises ValueError if prefix is invalid or format is corrupt.
    """
    if not callback_data or not callback_data.startswith(CALLBACK_PREFIX):
        raise ValueError(
            f"Invalid callback data: '{callback_data}'. Expected prefix '{CALLBACK_PREFIX}'."
        )

    remainder = callback_data[len(CALLBACK_PREFIX):]
    parts = remainder.split(":", 1)
    if len(parts) != 2:
        raise ValueError(f"Malformed callback data: '{callback_data}'. Expected 'cat:<action>:<payload>'.")

    action, payload = parts[0].strip().lower(), parts[1].strip()

    if action in ("approve", "app"):
        norm_action = ACTION_APPROVE
    elif action in ("reject", "rej"):
        norm_action = ACTION_REJECT
    else:
        raise ValueError(f"Unknown callback action '{action}' in callback_data: '{callback_data}'.")

    if not payload:
        raise ValueError(f"Empty category payload in callback_data: '{callback_data}'.")

    if payload.startswith(HASH_PREFIX):
        hash_token = payload[len(HASH_PREFIX):]
        return norm_action, hash_token, True

    return norm_action, payload, False


def resolve_slug(
    slug_or_hash: str,
    is_hashed: bool,
    tracker: CategoryDiscoveryTracker,
) -> str:
    """Resolves raw slug or hash token to the canonical category_slug from tracker state."""
    if not is_hashed:
        return slug_or_hash

    state = tracker.load()
    # 1. Search emerging clusters
    for cluster in state.clusters.values():
        h = hashlib.sha256(cluster.category_slug.encode("utf-8")).hexdigest()[:HASH_TOKEN_LEN]
        if h == slug_or_hash:
            return cluster.category_slug

    # 2. Search already approved registry categories
    registry_state = tracker.registry.load()
    for cat in registry_state.categories.values():
        h = hashlib.sha256(cat.category_slug.encode("utf-8")).hexdigest()[:HASH_TOKEN_LEN]
        if h == slug_or_hash:
            return cat.category_slug

    raise KeyError(f"Unable to resolve hashed category slug token '{slug_or_hash}' against active clusters.")


def build_category_approval_keyboard(category_slug: str) -> Dict[str, Any]:
    """Constructs a Telegram InlineKeyboardMarkup dictionary with Approve and Reject buttons."""
    cb_approve = encode_callback_data(ACTION_APPROVE, category_slug)
    cb_reject = encode_callback_data(ACTION_REJECT, category_slug)

    return {
        "inline_keyboard": [
            [
                {"text": "✅ Approva", "callback_data": cb_approve},
                {"text": "❌ Rifiuta", "callback_data": cb_reject},
            ]
        ]
    }


def build_category_approval_keyboard_from_request(request: CategoryApprovalRequest) -> Dict[str, Any]:
    """Constructs an inline keyboard directly from a CategoryApprovalRequest DTO."""
    return build_category_approval_keyboard(request.category_slug)


def verify_callback_user(user_id: int, authorized_chat_id: Optional[int] = None) -> bool:
    """Validates that the callback originator matches settings.TELEGRAM_CHAT_ID."""
    if authorized_chat_id is not None:
        expected_id = authorized_chat_id
    else:
        try:
            expected_id = get_settings().TELEGRAM_CHAT_ID
        except Exception:
            expected_id = 234474143
    return int(user_id) == int(expected_id)


def handle_callback_query(
    callback_data: str,
    user_id: int,
    gmail_client: Optional[Any] = None,
    tracker: Optional[CategoryDiscoveryTracker] = None,
    bot_client: Optional[Any] = None,
    callback_query_id: Optional[str] = None,
    raise_on_unauthorized: bool = True,
) -> str:
    """Core Telegram Callback Query Handler for Category Approval/Rejection.

    Security Policy: Rejects any user_id != settings.TELEGRAM_CHAT_ID.
    Approve: tracker.approve_category -> Gmail label created -> approved_categories.json updated.
    Reject: tracker.reject_category -> Cluster muted for 30 days.
    Answers Telegram callback query via bot_client.answer_callback_query if provided.
    Returns feedback message string.
    """
    try:
        expected_id = get_settings().TELEGRAM_CHAT_ID
    except Exception:
        expected_id = 234474143

    # 1. Security Gate
    if not verify_callback_user(user_id, expected_id):
        logger.warning(
            "SECURITY VIOLATION: Unauthorized callback attempt from user_id=%s (authorized: %s)",
            user_id,
            expected_id,
        )
        if bot_client and callback_query_id:
            try:
                bot_client.answer_callback_query(
                    callback_query_id=callback_query_id,
                    text="⛔ Accesso non autorizzato.",
                    show_alert=True,
                )
            except Exception as err:
                logger.error("Failed to answer unauthorized callback: %s", err)

        if raise_on_unauthorized:
            raise SecurityError(
                f"Unauthorized Telegram callback query from user_id {user_id}. Expected {expected_id}."
            )
        return "⛔ Accesso negato: utente non autorizzato."

    # 2. Handle interactive message & bot actions
    if callback_data.startswith("msg:read:"):
        msg_id = callback_data[len("msg:read:"):].strip()
        ok = True
        if gmail_client and msg_id:
            try:
                if hasattr(gmail_client, "mark_as_read_batch"):
                    gmail_client.mark_as_read_batch([msg_id])
                elif hasattr(gmail_client, "mark_as_read"):
                    gmail_client.mark_as_read(msg_id)
                feedback_message = f"✅ Email {msg_id} segnata come letta su Gmail!"
                toast_text = "✅ Email segnata come letta!"
            except Exception as err:
                logger.error("Failed to mark message %s as read: %s", msg_id, err)
                feedback_message = f"⚠️ Errore segna come letta: {err}"
                toast_text = "⚠️ Errore durante l'operazione."
                ok = False
        else:
            feedback_message = f"ℹ️ Email {msg_id} segnata come letta (simulata)."
            toast_text = "✅ Email segnata come letta!"

        if bot_client and callback_query_id:
            try:
                bot_client.answer_callback_query(
                    callback_query_id=callback_query_id,
                    text=toast_text,
                    show_alert=not ok,
                )
            except Exception as err:
                logger.warning("Could not answer callback query %s: %s", callback_query_id, err)
        return feedback_message

    if callback_data == "bot:sync":
        feedback_message = "🔄 Sincronizzazione richiesta avviata!"
        toast_text = "🔄 Sincronizzazione avviata..."
        if bot_client and callback_query_id:
            try:
                bot_client.answer_callback_query(
                    callback_query_id=callback_query_id,
                    text=toast_text,
                    show_alert=False,
                )
            except Exception as err:
                logger.warning("Could not answer callback query %s: %s", callback_query_id, err)
        return feedback_message

    if callback_data == "noop":
        if bot_client and callback_query_id:
            try:
                bot_client.answer_callback_query(
                    callback_query_id=callback_query_id,
                    text="✓ Email già contrassegnata come letta.",
                    show_alert=False,
                )
            except Exception:
                pass
        return "✓ Già elaborata."

    # 3. Decode Category Callback Data
    try:
        action, slug_or_hash, is_hashed = decode_callback_data(callback_data)
    except ValueError as err:
        logger.error("Invalid callback data '%s': %s", callback_data, err)
        if bot_client and callback_query_id:
            bot_client.answer_callback_query(
                callback_query_id=callback_query_id,
                text="⚠️ Richiesta non valida.",
                show_alert=True,
            )
        return f"⚠️ Errore callback data: {err}"

    # 3. Resolve Slug
    active_tracker = tracker or CategoryDiscoveryTracker()
    try:
        slug = resolve_slug(slug_or_hash, is_hashed=is_hashed, tracker=active_tracker)
    except KeyError as err:
        logger.error("Failed to resolve slug '%s': %s", slug_or_hash, err)
        error_msg = f"⚠️ Categoria non trovata: {slug_or_hash}"
        if bot_client and callback_query_id:
            bot_client.answer_callback_query(
                callback_query_id=callback_query_id,
                text=error_msg,
                show_alert=True,
            )
        return error_msg

    # 4. Dispatch Action
    if action == ACTION_APPROVE:
        ok, result_msg = active_tracker.approve_category(
            category_slug=slug,
            gmail_client=gmail_client,
            retroactive_labeling=True,
        )
        cluster = active_tracker.load().clusters.get(slug)
        label_name = cluster.proposed_label_name if cluster else slug

        if ok:
            feedback_message = f"✅ Categoria '{label_name}' approvata e creata su Gmail!"
            toast_text = f"✅ '{label_name}' approvata!"
        else:
            feedback_message = f"⚠️ Errore approvazione categoria '{label_name}': {result_msg}"
            toast_text = "⚠️ Errore approvazione."

    elif action == ACTION_REJECT:
        ok, result_msg = active_tracker.reject_category(category_slug=slug)
        cluster = active_tracker.load().clusters.get(slug)
        label_name = cluster.proposed_label_name if cluster else slug

        if ok:
            feedback_message = (
                f"❌ Categoria '{label_name}' rifiutata. Proposte silenziate per "
                f"{active_tracker.mute_duration_days} giorni."
            )
            toast_text = f"❌ '{label_name}' rifiutata."
        else:
            feedback_message = f"⚠️ Errore rifiuto categoria '{label_name}': {result_msg}"
            toast_text = "⚠️ Errore rifiuto."
    else:
        feedback_message = f"⚠️ Azione non supportata: '{action}'."
        toast_text = "⚠️ Azione sconosciuta."

    # 5. Answer Telegram Callback Query
    if bot_client and callback_query_id:
        try:
            bot_client.answer_callback_query(
                callback_query_id=callback_query_id,
                text=toast_text,
                show_alert=not ok,
            )
        except Exception as err:
            logger.warning("Could not answer callback query %s: %s", callback_query_id, err)

    return feedback_message


def process_telegram_callback_update(
    update: Dict[str, Any],
    gmail_client: Optional[Any] = None,
    tracker: Optional[CategoryDiscoveryTracker] = None,
    bot_client: Optional[Any] = None,
) -> Optional[str]:
    """High-level dispatcher for raw Telegram updates received via webhook POST.

    Extracts callback_query payload, enforces security, dispatches action,
    and updates original message to eliminate re-clicks.
    """
    if "callback_query" not in update:
        logger.debug("Received update without callback_query; skipping callback processor.")
        return None

    cb = update["callback_query"]
    query_id = cb.get("id")
    callback_data = cb.get("data", "")
    from_user = cb.get("from", {})
    user_id = from_user.get("id")

    if user_id is None:
        logger.warning("CallbackQuery missing 'from.id'; rejecting update.")
        return None

    result_text = handle_callback_query(
        callback_data=callback_data,
        user_id=int(user_id),
        gmail_client=gmail_client,
        tracker=tracker,
        bot_client=bot_client,
        callback_query_id=query_id,
        raise_on_unauthorized=False,
    )

    # Remove inline keyboard on original message to prevent replay clicks
    msg = cb.get("message", {})
    chat_id = msg.get("chat", {}).get("id")
    message_id = msg.get("message_id")

    if bot_client and chat_id and message_id and hasattr(bot_client, "edit_message_reply_markup"):
        try:
            if callback_data.startswith("msg:read:"):
                mid = callback_data[len("msg:read:"):].strip()
                gmail_url = f"https://mail.google.com/mail/u/0/#inbox/{mid}" if mid else "https://mail.google.com/mail/u/0/#inbox"
                updated_markup = {
                    "inline_keyboard": [
                        [
                            {"text": "✉️ Apri in Gmail", "url": gmail_url},
                            {"text": "✓ Già Letta", "callback_data": "noop"},
                        ]
                    ]
                }
                bot_client.edit_message_reply_markup(
                    chat_id=int(chat_id),
                    message_id=int(message_id),
                    reply_markup=updated_markup,
                )
            elif (
                callback_data != "noop"
                and not callback_data.startswith("bot:")
                and not (result_text or "").startswith(("⚠️", "⛔"))
            ):
                bot_client.edit_message_reply_markup(
                    chat_id=int(chat_id),
                    message_id=int(message_id),
                    reply_markup=None,
                )
        except Exception as err:
            logger.debug("Could not edit reply markup for message %s: %s", message_id, err)

    return result_text
