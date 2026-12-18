"""Telegram HTML Message Formatter, Sanitizer, and Safe Chunking Engine.

Handles HTML escaping, Europe/Rome datetime formatting, personal alert templates,
periodic digest reports, category proposal cards, and safe 4000-character chunking
with dynamic HTML tag balancing for Telegram Bot API (@Maiil78_bot).
"""

from __future__ import annotations

from datetime import datetime, timezone
import email.utils
import html
import re
from typing import Any, Optional
from zoneinfo import ZoneInfo

from mail_manager.ai.models import (
    EmailClassificationResult,
    EmergingPatternProposal,
)
from mail_manager.core.state import DigestWindowStats
from mail_manager.gmail.models import EmailMessage

# Europe/Rome timezone definition
ROME_TZ = ZoneInfo("Europe/Rome")

# Locale-independent Italian month names
ITALIAN_MONTHS = {
    1: "Gennaio",
    2: "Febbraio",
    3: "Marzo",
    4: "Aprile",
    5: "Maggio",
    6: "Giugno",
    7: "Luglio",
    8: "Agosto",
    9: "Settembre",
    10: "Ottobre",
    11: "Novembre",
    12: "Dicembre",
}

# Regex for Telegram HTML tags
TAG_REGEX = re.compile(r"</?([a-zA-Z0-9_-]+)(?:\s+[^>]*?)?>")


def escape_html(text: Optional[Any]) -> str:
    """Escapes HTML special characters (&, <, >) for Telegram HTML mode.

    Uses quote=False to preserve regular quotes in chat text while safely
    neutralizing any angle brackets or ampersands.

    Args:
        text: Raw string or object to escape.

    Returns:
        HTML-sanitized string.
    """
    if text is None:
        return ""
    return html.escape(str(text), quote=False)


def format_sender(sender: Optional[str]) -> str:
    """Normalizes and escapes an RFC 2822 sender header.

    Splits display name and email address so that angle brackets in
    'Name <email@domain>' are escaped to '&lt;email@domain&gt;', preventing
    Telegram HTML entity parsing errors.

    Args:
        sender: Raw From header string.

    Returns:
        Formatted and sanitized sender string.
    """
    if not sender or not sender.strip():
        return "Mittente sconosciuto"

    if "<" not in sender and "@" not in sender:
        return escape_html(sender.strip())

    name, addr = email.utils.parseaddr(sender)
    name = name.strip("\"' ")
    addr = addr.strip()

    if name and addr:
        return f"{escape_html(name)} &lt;{escape_html(addr)}&gt;"
    elif addr:
        return escape_html(addr)
    elif name:
        return escape_html(name)
    return escape_html(sender.strip())


def format_datetime_rome(dt: Optional[datetime], include_time: bool = True) -> str:
    """Converts a datetime into Italian local time (Europe/Rome).

    Uses a deterministic dictionary of Italian month names to guarantee
    consistent rendering regardless of host OS locale configuration.

    Args:
        dt: Aware or naive datetime (assumed UTC if naive).
        include_time: If True, appends hours and minutes.

    Returns:
        Formatted Italian timestamp (e.g., '31 Ottobre 2026, 14:30').
    """
    if dt is None:
        return "Data non disponibile"

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)

    rome_dt = dt.astimezone(ROME_TZ)
    month_name = ITALIAN_MONTHS.get(rome_dt.month, str(rome_dt.month))

    if include_time:
        return f"{rome_dt.day} {month_name} {rome_dt.year}, {rome_dt.strftime('%H:%M')}"
    return f"{rome_dt.day} {month_name} {rome_dt.year}"


def format_personal_alert(
    email: EmailMessage,
    classification: Optional[EmailClassificationResult] = None,
    summary: Optional[str] = None,
    include_link: bool = True,
) -> str:
    """Formats an immediate Telegram HTML notification for a personal communication.

    Args:
        email: Canonical EmailMessage instance.
        classification: Optional classification result with summary and urgency.
        summary: Explicit summary override if classification is absent.
        include_link: If True, appends a direct web link to open the email in Gmail.

    Returns:
        Formatted HTML message string.
    """
    escaped_sender = format_sender(email.sender)
    escaped_subject = escape_html(email.subject or "(Nessun oggetto)")
    formatted_date = format_datetime_rome(email.date)

    if classification and classification.summary:
        raw_summary = classification.summary
    elif summary:
        raw_summary = summary
    elif email.snippet:
        raw_summary = email.snippet
    else:
        raw_summary = "Nessuna sintesi disponibile."

    escaped_summary = escape_html(raw_summary.strip())

    lines = [
        "━━━━━━━━━━━━━━━━━━━━",
        "📬 <b>Nuova Comunicazione Personale</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"👤 <b>Da:</b> {escaped_sender}",
        f"📌 <b>Oggetto:</b> {escaped_subject}",
        f"🕒 <b>Ricevuta:</b> {formatted_date}",
    ]

    if classification and classification.is_personal_urgent:
        lines.append("⚡ <b>Priorità:</b> Urgente / Richiede attenzione")

    lines.append(f"\n📝 <b>Sintesi AI:</b>\n{escaped_summary}")
    lines.append("━━━━━━━━━━━━━━━━━━━━")

    if include_link and email.id:
        gmail_url = f"https://mail.google.com/mail/u/0/#inbox/{email.id}"
        lines.append(f'\n🔗 <a href="{gmail_url}">Apri in Gmail</a>')

    return "\n".join(lines)


def _extract_item_summary(item: Any) -> tuple[str, str, str]:
    """Helper to extract (sender, subject, summary) from varied item representations."""
    if isinstance(item, tuple) and len(item) == 2:
        msg, clf = item
        sender = getattr(msg, "sender", "")
        subject = getattr(msg, "subject", "")
        summary = getattr(clf, "summary", "") or getattr(msg, "snippet", "")
        return sender, subject, summary

    if hasattr(item, "sender") and hasattr(item, "subject"):
        sender = getattr(item, "sender", "")
        subject = getattr(item, "subject", "")
        summary = getattr(item, "snippet", "")
        return sender, subject, summary

    if isinstance(item, dict):
        sender = item.get("sender", "")
        subject = item.get("subject", "")
        summary = item.get("summary", item.get("snippet", ""))
        return sender, subject, summary

    return str(item), "", ""


def _extract_sender_display(sender_str: str) -> str:
    """Extracts a short display name or clean email for compact list lines."""
    name, addr = email.utils.parseaddr(sender_str)
    name = name.strip("\"' ")
    if name:
        return escape_html(name)
    if addr:
        return escape_html(addr)
    return escape_html(sender_str.split("<")[0].strip()) or "Sconosciuto"


def build_personal_alert_keyboard(message_id: str) -> dict[str, Any]:
    """Constructs an interactive inline keyboard for a personal email notification.

    Buttons:
    - [ ✉️ Apri in Gmail ]: direct deep link to the email.
    - [ ✅ Segna come Letta ]: callback to remove UNREAD status directly from Telegram.
    """
    gmail_url = f"https://mail.google.com/mail/u/0/#inbox/{message_id}" if message_id else "https://mail.google.com/mail/u/0/#inbox"
    return {
        "inline_keyboard": [
            [
                {"text": "✉️ Apri in Gmail", "url": gmail_url},
                {"text": "✅ Segna come Letta", "callback_data": f"msg:read:{message_id}"},
            ]
        ]
    }


def build_report_keyboard() -> dict[str, Any]:
    """Constructs an interactive inline keyboard for morning briefing and evening reports.

    Buttons:
    - [ 📬 Posta in Arrivo ]: direct deep link to Gmail INBOX.
    - [ 🔄 Sincronizza Ora ]: triggers an on-demand sync cycle.
    """
    return {
        "inline_keyboard": [
            [
                {"text": "📬 Posta in Arrivo", "url": "https://mail.google.com/mail/u/0/#inbox"},
                {"text": "🔄 Sincronizza Ora", "callback_data": "bot:sync"},
            ]
        ]
    }


def format_morning_briefing(
    stats: Optional[DigestWindowStats | dict[str, Any]] = None,
    personal_items: Optional[list[Any]] = None,
    transactional_items: Optional[list[Any]] = None,
    discount_items: Optional[list[dict[str, Any]]] = None,
    auto_read_items: Optional[list[dict[str, Any]]] = None,
    max_items_per_section: int = 10,
) -> str:
    """Formats the interactive morning briefing (08:00) with Inbox Zero status, active discounts and services."""
    now_rome = datetime.now(ROME_TZ)
    date_str = format_datetime_rome(now_rome, include_time=False)

    pers_count = len(personal_items or [])
    auto_count = len(auto_read_items or [])
    trans_count = len(transactional_items or [])
    disc_list = discount_items or []

    lines = [
        "━━━━━━━━━━━━━━━━━━━━",
        "🌅 <b>BUONGIORNO FRANCESCO! ☀️</b>",
        f"<i>Briefing Posta Elettronica — {date_str}, 08:00</i>",
        "━━━━━━━━━━━━━━━━━━━━",
        "",
        "📬 <b>STATO POSTA IN ARRIVO (INBOX ZERO)</b>",
        f"• 👤 <b>In arrivo:</b> <b>{pers_count}</b> comunicazioni personali in attesa",
        f"• 🧹 <b>Notturne archiviate:</b> <b>{auto_count}</b> email tra notifiche e servizi",
    ]

    if personal_items:
        lines.append("\n👥 <b>COMUNICAZIONI PERSONALI RECENTI:</b>")
        for item in personal_items[:max_items_per_section]:
            snd, sbj, smm = _extract_item_summary(item)
            display_name = _extract_sender_display(snd)
            escaped_sbj = escape_html(sbj or "(Nessun oggetto)")
            lines.append(f"• <b>{display_name}:</b> {escaped_sbj}")
            if smm:
                lines.append(f"  <i>💬 {escape_html(smm.strip())}</i>")

    if transactional_items:
        lines.append(f"\n🧾 <b>NOTIFICHE &amp; SERVIZI RECENTI ({trans_count})</b>")
        for item in transactional_items[:max_items_per_section]:
            snd, sbj, _ = _extract_item_summary(item)
            display_name = _extract_sender_display(snd)
            escaped_sbj = escape_html(sbj or "(Notifica di servizio)")
            lines.append(f"• <b>{display_name}:</b> {escaped_sbj}")

    lines.append("")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("<i>Monitoraggio attivo ogni 20 minuti in cloud. Buona giornata!</i>")
    return "\n".join(lines)


def format_evening_report(
    stats: Optional[DigestWindowStats | dict[str, Any]] = None,
    personal_items: Optional[list[Any]] = None,
    transactional_items: Optional[list[Any]] = None,
    proposals: Optional[list[Any]] = None,
    discount_items: Optional[list[dict[str, Any]]] = None,
    auto_read_items: Optional[list[dict[str, Any]]] = None,
    max_items_per_section: int = 15,
) -> str:
    """Formats the comprehensive evening report (20:00) with daily metrics and label activity.

    Promotions are kept purely as an aggregate counter; promotional lists are reserved for the weekly recap.
    """
    now_rome = datetime.now(ROME_TZ)
    date_str = format_datetime_rome(now_rome, include_time=False)

    promo_count = 0
    pers_count = len(personal_items or [])
    trans_count = len(transactional_items or [])

    if stats is not None:
        if isinstance(stats, dict):
            promo_count = stats.get("promotions_neutralized", promo_count)
            pers_count = stats.get("personal_messages", pers_count)
            trans_count = stats.get("transactional_messages", trans_count)
        else:
            promo_count = getattr(stats, "promotions_neutralized", promo_count)
            pers_count = getattr(stats, "personal_messages", pers_count)
            trans_count = getattr(stats, "transactional_messages", trans_count)

    auto_items = auto_read_items or []

    lines = [
        "━━━━━━━━━━━━━━━━━━━━",
        "🌙 <b>BUONASERA FRANCESCO! ✨</b>",
        f"<i>Riepilogo Giornaliero Posta — {date_str}, 20:00</i>",
        "━━━━━━━━━━━━━━━━━━━━",
        "",
        "📊 <b>BILANCIO DELLA GIORNATA</b>",
        f"• 🧹 <b>Promozioni Neutralizzate:</b> <b>{promo_count}</b> email segnate come già lette",
        f"• 👤 <b>Messaggi Personali:</b> <b>{pers_count}</b> ricevuti",
        f"• 🧾 <b>Notifiche Gestite:</b> <b>{trans_count}</b> avvisi transazionali",
        f"• ✅ <b>Archiviate in Automatico:</b> <b>{len(auto_items)}</b> non urgenti",
    ]

    # Personal section
    lines.append("")
    lines.append(f"👥 <b>COMUNICAZIONI PERSONALI ({pers_count}):</b>")
    if personal_items:
        for item in personal_items[:max_items_per_section]:
            snd, sbj, smm = _extract_item_summary(item)
            display_name = _extract_sender_display(snd)
            escaped_sbj = escape_html(sbj or "(Nessun oggetto)")
            line = f"• <b>{display_name}:</b> {escaped_sbj}"
            if smm:
                line += f"\n  <i>💬 {escape_html(smm.strip())}</i>"
            lines.append(line)
        if len(personal_items) > max_items_per_section:
            remaining = len(personal_items) - max_items_per_section
            lines.append(f"• <i>... e altre {remaining} comunicazioni personali.</i>")
    else:
        lines.append("• <i>Nessuna nuova comunicazione personale oggi.</i>")

    # Activity by label
    if auto_items:
        lines.append("")
        lines.append(f"📁 <b>ATTIVITÀ PER ETICHETTA DEDICATA ({len(auto_items)}):</b>")
        by_label: dict[str, list[dict[str, Any]]] = {}
        for it in auto_items:
            by_label.setdefault(it.get("label", "Altre Email"), []).append(it)
        for lbl, its in by_label.items():
            lines.append(f"• 📂 <b>{escape_html(lbl)}:</b> {len(its)} email")

    # Proposals section
    if proposals:
        lines.append("")
        lines.append("💡 <b>NUOVE CATEGORIE PROPOSTE:</b>")
        for prop in proposals:
            if hasattr(prop, "proposed_label_name") and hasattr(prop, "category_slug"):
                lbl = escape_html(getattr(prop, "proposed_label_name"))
                slg = escape_html(getattr(prop, "category_slug"))
                dsc = escape_html(getattr(prop, "description", ""))
                cnt = getattr(prop, "occurrence_count", None)
                cnt_str = f" [<b>{cnt}</b> email]" if cnt is not None else ""
                lines.append(f"• 📂 <b>{lbl}</b> (<code>{slg}</code>){cnt_str}: {dsc}")
            elif isinstance(prop, dict):
                lbl = escape_html(prop.get("proposed_label_name", ""))
                slg = escape_html(prop.get("category_slug", ""))
                dsc = escape_html(prop.get("description", ""))
                cnt = prop.get("occurrence_count")
                cnt_str = f" [<b>{cnt}</b> email]" if cnt is not None else ""
                lines.append(f"• 📂 <b>{lbl}</b> (<code>{slg}</code>){cnt_str}: {dsc}")

    lines.append("")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("🎯 <i>Posta in arrivo mantenuta a Inbox Zero al 100%. Buona serata!</i>")
    return "\n".join(lines)


def format_weekly_promotions_summary(items: Optional[list[dict[str, Any]]] = None) -> str:
    """Formats an ultra-compact weekly promotions recap (strictly max 10 lines).

    Structure:
    ━━━━━━━━━━━━━━━━━━━━
    🏷️ <b>RECAP SETTIMANALE PROMO &amp; COMMERCIALI</b>
    ━━━━━━━━━━━━━━━━━━━━
    <i>Sintesi rapida delle email commerciali archiviate negli ultimi 7 giorni:</i>
    • <b>Brand/Categoria:</b> Sintesi offerta o codice valido
    • <b>Brand/Categoria:</b> Sintesi offerta o codice valido
    • <b>Brand/Categoria:</b> Sintesi offerta o codice valido
    ━━━━━━━━━━━━━━━━━━━━
    🗑️ <i>Tutte le relative email restano archiviate nell'etichetta dedicata.</i>
    """
    lines: list[str] = [
        "━━━━━━━━━━━━━━━━━━━━",
        "🏷️ <b>RECAP SETTIMANALE PROMO &amp; COMMERCIALI</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        "<i>Sintesi rapida delle email commerciali archiviate negli ultimi 7 giorni:</i>",
    ]

    clean_items = items or []
    if clean_items:
        # At most 4 items to ensure max 10 lines total
        for it in clean_items[:4]:
            raw_brand = it.get("brand") or _extract_sender_display(it.get("sender", "")) or "Offerta"
            brand = escape_html(raw_brand)
            raw_offer = it.get("offer") or it.get("summary") or it.get("subject") or "Promozione attiva"
            offer = escape_html(raw_offer)
            badge = it.get("badge")
            if badge:
                lines.append(f"• <b>{brand}:</b> {offer} (<i>{escape_html(badge)}</i>)")
            else:
                lines.append(f"• <b>{brand}:</b> {offer}")
    else:
        lines.append("• <i>Nessuna offerta commerciale archiviata questa settimana.</i>")

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("🗑️ <i>Tutte le relative email restano archiviate nell'etichetta dedicata.</i>")

    # Hard enforcement: ensure no more than 10 lines
    return "\n".join(lines[:10])


def format_promotions_and_discounts_section(
    discount_items: list[dict[str, Any]],
    newsletter_items: list[dict[str, Any]],
    auto_read_items: Optional[list[dict[str, Any]]] = None,
) -> str:
    """Formats the standalone promotions, discounts and automated read digest."""
    total_promos = len(discount_items) + len(newsletter_items)
    lines = [
        "━━━━━━━━━━━━━━━━━━━━",
        "🏷 <b>RAPPORTO GIORNALIERO PROMOZIONI &amp; SCONTI</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"🧹 <i>{total_promos} promozioni tolte dalla Posta in arrivo e spostate in <b>Promozioni &amp; Sconti</b>.</i>",
        "",
        f"🎁 <b>SCONTI &amp; BONUS UTILIZZABILI ({len(discount_items)})</b>",
    ]
    if discount_items:
        for idx, it in enumerate(discount_items[:20], 1):
            s_clean = format_sender(it.get("sender", ""))
            subj_clean = escape_html(it.get("subject", ""))
            sum_clean = escape_html(it.get("summary", ""))
            b_clean = escape_html(it.get("badge", ""))
            badge_str = f" — <b>{b_clean}</b>" if b_clean else ""
            lines.append(
                f"{idx}. <b>{s_clean}</b>{badge_str}\n"
                f"   📌 <i>{subj_clean}</i>\n"
                f"   💬 {sum_clean}"
            )
    else:
        lines.append("<i>Nessuno sconto attivo rilevato oggi.</i>")

    if newsletter_items:
        lines.append("")
        lines.append(f"📰 <b>SINTESI ALTRE PROMO &amp; NEWSLETTER ({len(newsletter_items)})</b>")
        for it in newsletter_items[:25]:
            s_clean = format_sender(it.get("sender", ""))
            subj_clean = escape_html(it.get("subject", ""))
            lines.append(f"• <b>{s_clean}</b>: {subj_clean}")

    if auto_read_items:
        lines.append("")
        lines.append(f"✅ <b>SEGNATE COME LETTE IN AUTOMATICO ({len(auto_read_items)})</b>")
        by_label: dict[str, list[dict[str, Any]]] = {}
        for it in auto_read_items:
            by_label.setdefault(it.get("label", "Altre Email"), []).append(it)
        for lbl, its in by_label.items():
            lines.append(f"📁 <b>{escape_html(lbl)}</b> ({len(its)})")
            for it in its[:15]:
                s_clean = format_sender(it.get("sender", ""))
                subj_clean = escape_html(it.get("subject", ""))
                lines.append(f"• <b>{s_clean}</b>: {subj_clean}")

    lines.append("")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    return "\n".join(lines)


def format_digest_report(
    stats: Optional[DigestWindowStats | dict[str, Any]] = None,
    personal_items: Optional[list[Any]] = None,
    transactional_items: Optional[list[Any]] = None,
    proposals: Optional[list[Any]] = None,
    window_description: Optional[str] = None,
    max_items_per_section: int = 15,
    digest_type: str = "standard",
    discount_items: Optional[list[dict[str, Any]]] = None,
    auto_read_items: Optional[list[dict[str, Any]]] = None,
) -> str:
    """Formats a comprehensive periodic digest report.

    Args:
        stats: Aggregated counters (DigestWindowStats or dict).
        personal_items: List of personal email summaries.
        transactional_items: List of transactional notification summaries.
        proposals: List of dynamic category proposals detected.
        window_description: Optional human interval description (e.g. 'Ultime 24 ore').
        max_items_per_section: Maximum individual items to show per list before capping.
        digest_type: Report type ('standard', 'morning', or 'evening').
        discount_items: Optional list of detected discount items.
        auto_read_items: Optional list of automated read items.

    Returns:
        Formatted HTML digest report string.
    """
    if digest_type == "morning":
        return format_morning_briefing(
            stats=stats,
            personal_items=personal_items,
            transactional_items=transactional_items,
            discount_items=discount_items,
            auto_read_items=auto_read_items,
            max_items_per_section=max_items_per_section,
        )
    if digest_type == "evening":
        return format_evening_report(
            stats=stats,
            personal_items=personal_items,
            transactional_items=transactional_items,
            proposals=proposals,
            discount_items=discount_items,
            auto_read_items=auto_read_items,
            max_items_per_section=max_items_per_section,
        )

    # Extract counter statistics
    promo_count = 0
    pers_count = len(personal_items or [])
    trans_count = len(transactional_items or [])

    if stats is not None:
        if isinstance(stats, dict):
            promo_count = stats.get("promotions_neutralized", promo_count)
            pers_count = stats.get("personal_messages", pers_count)
            trans_count = stats.get("transactional_messages", trans_count)
        else:
            promo_count = getattr(stats, "promotions_neutralized", promo_count)
            pers_count = getattr(stats, "personal_messages", pers_count)
            trans_count = getattr(stats, "transactional_messages", trans_count)

    # Interval subtitle
    if window_description:
        sub_title = f"<i>Intervallo: {escape_html(window_description)}</i>"
    elif stats is not None and hasattr(stats, "window_start_timestamp") and hasattr(stats, "window_end_timestamp"):
        start_ts = getattr(stats, "window_start_timestamp")
        end_ts = getattr(stats, "window_end_timestamp")
        if start_ts and end_ts:
            start_dt = datetime.fromtimestamp(start_ts, tz=timezone.utc)
            end_dt = datetime.fromtimestamp(end_ts, tz=timezone.utc)
            start_str = format_datetime_rome(start_dt)
            end_str = format_datetime_rome(end_dt)
            sub_title = f"<i>Intervallo: da {start_str} a {end_str}</i>"
        else:
            sub_title = f"<i>Intervallo: {format_datetime_rome(datetime.now(timezone.utc), include_time=False)}</i>"
    else:
        sub_title = f"<i>Intervallo: {format_datetime_rome(datetime.now(timezone.utc), include_time=False)}</i>"

    sections = [
        "📊 <b>Riepilogo Posta Elettronica — Ultimo Periodo</b>",
        sub_title,
        "",
        f"📉 <b>Promozioni Neutralizzate:</b> <b>{promo_count}</b> email segnate come già lette",
        "",
        f"👥 <b>Comunicazioni Personali ({pers_count}):</b>",
    ]

    # Section 1: Personal communications
    if personal_items:
        for item in personal_items[:max_items_per_section]:
            snd, sbj, smm = _extract_item_summary(item)
            display_name = _extract_sender_display(snd)
            escaped_sbj = escape_html(sbj or "(Nessun oggetto)")
            line = f"• <b>{display_name}:</b> {escaped_sbj}"
            if smm:
                line += f"\n  <i>{escape_html(smm.strip())}</i>"
            sections.append(line)
        if len(personal_items) > max_items_per_section:
            remaining = len(personal_items) - max_items_per_section
            sections.append(f"• <i>... e altre {remaining} comunicazioni personali.</i>")
    else:
        sections.append("• <i>Nessuna nuova comunicazione personale.</i>")

    sections.append("")
    sections.append(f"🧾 <b>Notifiche Transazionali ({trans_count}):</b>")

    # Section 2: Transactional notifications
    if transactional_items:
        for item in transactional_items[:max_items_per_section]:
            snd, sbj, _ = _extract_item_summary(item)
            display_name = _extract_sender_display(snd)
            escaped_sbj = escape_html(sbj or "(Notifica di servizio)")
            sections.append(f"• <b>{display_name}:</b> {escaped_sbj}")
        if len(transactional_items) > max_items_per_section:
            remaining = len(transactional_items) - max_items_per_section
            sections.append(f"• <i>... e altre {remaining} notifiche transazionali.</i>")
    else:
        sections.append("• <i>Nessuna notifica transazionale rilevata.</i>")

    sections.append("")
    sections.append("💡 <b>Nuove Categorie Proposte:</b>")

    # Section 3: Emerging category proposals
    if proposals:
        for prop in proposals:
            if hasattr(prop, "proposed_label_name") and hasattr(prop, "category_slug"):
                label = escape_html(getattr(prop, "proposed_label_name"))
                slug = escape_html(getattr(prop, "category_slug"))
                desc = escape_html(getattr(prop, "description", ""))
                count = getattr(prop, "occurrence_count", None)
                if count is not None:
                    sections.append(f"• 📂 <b>{label}</b> (<code>{slug}</code>) [<b>{count}</b> email]: {desc}")
                else:
                    sections.append(f"• 📂 <b>{label}</b> (<code>{slug}</code>): {desc}")
            elif isinstance(prop, dict):
                label = escape_html(prop.get("proposed_label_name", ""))
                slug = escape_html(prop.get("category_slug", ""))
                desc = escape_html(prop.get("description", ""))
                count = prop.get("occurrence_count")
                if count is not None:
                    sections.append(f"• 📂 <b>{label}</b> (<code>{slug}</code>) [<b>{count}</b> email]: {desc}")
                else:
                    sections.append(f"• 📂 <b>{label}</b> (<code>{slug}</code>): {desc}")
    else:
        sections.append("<i>Nessuna nuova categoria proposta in questo ciclo.</i>")

    return "\n".join(sections)


def format_category_proposal(
    proposal: Any,
) -> str:
    """Formats a standalone interactive proposal notification card.

    Args:
        proposal: EmergingPatternProposal, CategoryApprovalRequest, EmergingCluster, or dict.

    Returns:
        Formatted HTML proposal card string.
    """
    if isinstance(proposal, dict):
        label = escape_html(proposal.get("proposed_label_name", ""))
        slug = escape_html(proposal.get("category_slug", ""))
        desc = escape_html(proposal.get("description", ""))
        sample_subjects = proposal.get("sample_subjects") or []
        if not sample_subjects and proposal.get("sample_subject"):
            sample_subjects = [proposal.get("sample_subject")]
        sample_senders = proposal.get("sample_senders") or []
    else:
        label = escape_html(getattr(proposal, "proposed_label_name", ""))
        slug = escape_html(getattr(proposal, "category_slug", ""))
        desc = escape_html(getattr(proposal, "description", ""))
        sample_subjects = getattr(proposal, "sample_subjects", None)
        if not sample_subjects:
            single = getattr(proposal, "sample_subject", None)
            sample_subjects = [single] if single else []
        sample_senders = getattr(proposal, "sample_senders", []) or []

    lines = [
        "━━━━━━━━━━━━━━━━━━━━",
        "💡 <b>Proposta Nuova Categoria Rilevata</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        "Il sistema ha individuato un gruppo ricorrente di email:",
        f"📂 <b>Nome Proposto:</b> {label}",
        f"🏷️ <b>Identificatore:</b> <code>{slug}</code>",
        f"🔍 <b>Descrizione:</b> {desc}\n",
    ]

    samples: list[str] = []
    if sample_senders and sample_subjects:
        for snd, sbj in zip(sample_senders, sample_subjects):
            samples.append(f"• <i>{escape_html(snd)}:</i> {escape_html(sbj)}")
    elif sample_subjects:
        for sbj in sample_subjects:
            samples.append(f"• {escape_html(sbj)}")

    if samples:
        lines.append("<i>Esempi recenti:</i>")
        lines.extend(samples)
        lines.append("")

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append(f"Desideri creare l'etichetta Gmail <b>{label}</b> e abilitare la classificazione?")
    return "\n".join(lines)


# =====================================================================
# SAFE CHUNKING & HTML TAG BALANCER
# =====================================================================

def _get_open_tags(text: str) -> list[tuple[str, str]]:
    """Scans text and returns an ordered stack of currently unclosed HTML tags.

    Returns:
        List of tuples: (tag_name, full_opening_tag_string).
    """
    stack: list[tuple[str, str]] = []
    for match in TAG_REGEX.finditer(text):
        full_tag = match.group(0)
        tag_name = match.group(1).lower()

        if full_tag.startswith("</"):
            # Closing tag: search backwards to pop matching tag
            for i in range(len(stack) - 1, -1, -1):
                if stack[i][0] == tag_name:
                    stack.pop(i)
                    break
        else:
            # Self-closing or void tags can be ignored in Telegram HTML (<b>, <i>, <code>, <a>, <u>, <s>, <tg-spoiler>, <pre>)
            stack.append((tag_name, full_tag))
    return stack


def _adjust_cut_for_tags_and_entities(text: str, cut_idx: int) -> int:
    """Adjusts cut_idx to guarantee it does not fall inside an HTML tag or entity."""
    # Check if cut is inside an HTML tag <...>
    last_open_angle = text.rfind("<", 0, cut_idx)
    last_close_angle = text.rfind(">", 0, cut_idx)
    if last_open_angle > last_close_angle:
        cut_idx = last_open_angle

    # Check if cut is inside an entity &...; (e.g. &amp;, &#123;)
    last_amp = text.rfind("&", 0, cut_idx)
    last_semi = text.rfind(";", 0, cut_idx)
    if last_amp > last_semi and (cut_idx - last_amp) <= 12:
        cut_idx = last_amp

    return cut_idx


def split_message_chunks(
    text: str,
    max_chars: int = 4000,
    add_pagination: bool = False,
) -> list[str]:
    """Splits a long HTML message into safe chunks <= max_chars.

    Ensures that chunks split on double newlines or line boundaries where possible,
    never cut in the middle of HTML tags or entities, and dynamically balance open
    HTML tags so that every emitted chunk is valid HTML.

    Args:
        text: Input HTML text.
        max_chars: Maximum allowed characters per chunk (default 4000, max 4096).
        add_pagination: If True and multiple chunks exist, prefixes each chunk with
                        '[Parte X/N]\\n\\n'.

    Returns:
        List of properly chunked and balanced HTML strings.
    """
    if not text:
        return []

    if len(text) <= max_chars and not add_pagination:
        return [text]

    chunks: list[str] = []
    remaining = text

    # Reserve safety headroom for balancing tags (e.g. </b></i>) and pagination prefix
    headroom = 70 + (30 if add_pagination else 0)
    target_limit = max_chars - headroom
    if target_limit < 200:
        target_limit = max_chars // 2

    while remaining:
        if len(remaining) <= (max_chars - (30 if add_pagination else 0)):
            chunks.append(remaining)
            break

        search_window = remaining[:target_limit]

        # Priority 1: Double newline (paragraph break)
        cut = search_window.rfind("\n\n")
        if cut != -1 and cut >= target_limit * 0.3:
            cut += 2
        else:
            # Priority 2: Single newline (list or line break)
            cut = search_window.rfind("\n")
            if cut != -1 and cut >= target_limit * 0.3:
                cut += 1
            else:
                # Priority 3: Space (word boundary)
                cut = search_window.rfind(" ")
                if cut != -1 and cut >= target_limit * 0.3:
                    cut += 1
                else:
                    # Priority 4: Hard cut
                    cut = target_limit

        # Guard against splitting inside <tag> or &entity;
        cut = _adjust_cut_for_tags_and_entities(remaining, cut)
        if cut <= 0:
            # If shift backwards landed at 0, search forward for closing >
            tag_end = remaining.find(">", target_limit)
            if tag_end != -1 and tag_end <= max_chars - headroom:
                cut = tag_end + 1
            else:
                cut = target_limit

        chunk_body = remaining[:cut]
        remaining = remaining[cut:].lstrip("\n")

        # Balance tags for this chunk and prepare reopening tags for next chunk
        open_tags = _get_open_tags(chunk_body)
        if open_tags:
            closing_tags = "".join(f"</{t}>" for t, _ in reversed(open_tags))
            reopening_tags = "".join(full for _, full in open_tags)
            chunk_body = chunk_body + closing_tags
            remaining = reopening_tags + remaining

        chunks.append(chunk_body)

    # Optional pagination
    if add_pagination and len(chunks) > 1:
        total = len(chunks)
        chunks = [f"[Parte {i + 1}/{total}]\n\n{c}" for i, c in enumerate(chunks)]

    return chunks
