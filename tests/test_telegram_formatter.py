"""Unit tests for Telegram Message Formatter and Safe Chunking Engine."""

from __future__ import annotations

from datetime import datetime, timezone
import re
from typing import Any

import pytest

from mail_manager.ai.discovery import CategoryApprovalRequest
from mail_manager.ai.models import (
    EmailClassificationResult,
    EmergingPatternProposal,
    PrimaryCategory,
)
from mail_manager.core.state import DigestWindowStats
from mail_manager.gmail.models import EmailMessage
from mail_manager.telegram.formatter import (
    escape_html,
    format_category_proposal,
    format_datetime_rome,
    format_digest_report,
    format_personal_alert,
    format_sender,
    split_message_chunks,
)


# =====================================================================
# 1. HTML ESCAPING TESTS
# =====================================================================

def test_escape_html_basic_entities():
    """Converts &, <, > into safe HTML entities."""
    raw = "Formula: 5 < 10 & 20 > 15"
    escaped = escape_html(raw)
    assert escaped == "Formula: 5 &lt; 10 &amp; 20 &gt; 15"


def test_escape_html_preserves_quotes():
    """Preserves regular double and single quotes for clean readability."""
    raw = 'Hello "world" and \'friends\''
    escaped = escape_html(raw)
    assert escaped == 'Hello "world" and \'friends\''
    assert "&quot;" not in escaped
    assert "&#x27;" not in escaped


def test_escape_html_none_and_empty():
    """Handles None and empty strings safely."""
    assert escape_html(None) == ""
    assert escape_html("") == ""


def test_escape_html_numeric_and_objects():
    """Handles non-string types safely by converting to str."""
    assert escape_html(12345) == "12345"
    assert escape_html(3.14) == "3.14"


# =====================================================================
# 2. SENDER SANITIZATION TESTS
# =====================================================================

def test_format_sender_rfc2822_full():
    """Separates name and address and escapes address angle brackets."""
    sender = '"Francesco Martiri" <francesco05.martiri@gmail.com>'
    formatted = format_sender(sender)
    assert formatted == "Francesco Martiri &lt;francesco05.martiri@gmail.com&gt;"


def test_format_sender_plain_email():
    """Handles address-only senders without brackets."""
    sender = "info@service.it"
    formatted = format_sender(sender)
    assert formatted == "info@service.it"


def test_format_sender_with_ampersand_in_name():
    """Escapes ampersands in display name."""
    sender = "Ben & Jerry's <icecream@example.com>"
    formatted = format_sender(sender)
    assert formatted == "Ben &amp; Jerry's &lt;icecream@example.com&gt;"


def test_format_sender_name_only():
    """Handles sender with display name only."""
    assert format_sender("Mario Rossi") == "Mario Rossi"


def test_format_sender_raw_fallback():
    """Handles sender that fails parseaddr or falls back to raw."""
    assert format_sender("???") == "???"



# =====================================================================
# 3. LOCALIZED TIME FORMATTING TESTS
# =====================================================================

def test_format_datetime_rome_utc():
    """Converts UTC datetime to Europe/Rome local time."""
    # July in Rome is CEST (UTC+2) -> 12:30 UTC becomes 14:30 Rome
    dt = datetime(2026, 7, 15, 12, 30, tzinfo=timezone.utc)
    formatted = format_datetime_rome(dt)
    assert "Luglio 2026" in formatted
    assert "14:30" in formatted


def test_format_datetime_rome_dst_winter():
    """Converts winter date where Rome is CET (UTC+1)."""
    dt = datetime(2026, 1, 15, 10, 0, tzinfo=timezone.utc)
    formatted = format_datetime_rome(dt)
    assert formatted == "15 Gennaio 2026, 11:00"


def test_format_datetime_rome_naive():
    """Treats naive datetime as UTC origin."""
    dt = datetime(2026, 7, 10, 15, 45)
    formatted = format_datetime_rome(dt)
    # July is CEST (UTC+2) -> 17:45
    assert formatted == "10 Luglio 2026, 17:45"


def test_format_datetime_rome_without_time():
    """Excludes time when include_time=False."""
    dt = datetime(2026, 3, 20, 10, 0, tzinfo=timezone.utc)
    formatted = format_datetime_rome(dt, include_time=False)
    assert formatted == "20 Marzo 2026"


def test_format_datetime_rome_none():
    """Returns fallback string when datetime is None."""
    assert format_datetime_rome(None) == "Data non disponibile"


# =====================================================================
# 4. PERSONAL ALERT FORMATTER TESTS
# =====================================================================

def test_format_personal_alert_complete():
    """Formats full personal alert with classification and link."""
    email = EmailMessage(
        id="18b123456789abcd",
        thread_id="th123",
        sender="Mario Rossi <mario.rossi@gmail.com>",
        recipient="francesco05.martiri@gmail.com",
        subject="Progetto Antigravity - Documentazione finale",
        snippet="Snippet text",
        body_text="Testo completo email",
        date=datetime(2026, 10, 31, 12, 30, tzinfo=timezone.utc),
        label_ids=["INBOX"],
        headers={},
    )
    clf = EmailClassificationResult(
        message_id="18b123456789abcd",
        primary_category=PrimaryCategory.PERSONAL_CONVERSATIONS,
        confidence=0.98,
        summary="Mario invia la bozza contrattuale e propone una call lunedì.",
        is_personal_urgent=True,
    )
    output = format_personal_alert(email, clf)

    assert "📬 <b>Nuova Comunicazione Personale</b>" in output
    assert "Mario Rossi &lt;mario.rossi@gmail.com&gt;" in output
    assert "Progetto Antigravity - Documentazione finale" in output
    assert "⚡ <b>Priorità:</b> Urgente / Richiede attenzione" in output
    assert "Mario invia la bozza contrattuale e propone una call lunedì." in output
    assert "https://mail.google.com/mail/u/0/#inbox/18b123456789abcd" in output


def test_format_personal_alert_not_urgent():
    """Omits priority badge when email is not urgent."""
    email = EmailMessage(
        id="18b999",
        thread_id="th999",
        sender="Giulia <giulia@gmail.com>",
        recipient="francesco05.martiri@gmail.com",
        subject="Saluti",
        snippet="Ciao Francesco",
        body_text="Come stai?",
        date=datetime(2026, 5, 1, 9, 0, tzinfo=timezone.utc),
        label_ids=["INBOX"],
        headers={},
    )
    clf = EmailClassificationResult(
        message_id="18b999",
        primary_category=PrimaryCategory.PERSONAL_CONVERSATIONS,
        confidence=0.95,
        summary="Giulia invia i suoi saluti per il fine settimana.",
        is_personal_urgent=False,
    )
    output = format_personal_alert(email, clf)
    assert "⚡ <b>Priorità:</b>" not in output


def test_format_personal_alert_fallback_summary():
    """Uses explicit summary parameter or snippet if classification is missing."""
    now = datetime(2026, 5, 1, 9, 0, tzinfo=timezone.utc)
    email = EmailMessage(
        id="18b888",
        thread_id="th888",
        sender="Lucia <lucia@gmail.com>",
        recipient="francesco05.martiri@gmail.com",
        subject="",
        snippet="Snippet di riserva",
        body_text="",
        date=now,
        label_ids=["INBOX"],
        headers={},
    )
    # Using explicit summary override
    out1 = format_personal_alert(email, classification=None, summary="Sintesi manuale esplicita")
    assert "Sintesi manuale esplicita" in out1
    assert "(Nessun oggetto)" in out1

    # Falling back to snippet
    out2 = format_personal_alert(email, classification=None, summary=None)
    assert "Snippet di riserva" in out2


def test_format_personal_alert_xss_protection():
    """Injected HTML script tags in subject and summary are escaped."""
    now = datetime(2026, 5, 1, 9, 0, tzinfo=timezone.utc)
    email = EmailMessage(
        id="xss1",
        thread_id="thxss",
        sender="Hacker <evil@hack.com>",
        recipient="francesco05.martiri@gmail.com",
        subject="<script>alert('xss')</script>",
        snippet="snippet",
        body_text="",
        date=now,
        label_ids=[],
        headers={},
    )
    clf = EmailClassificationResult(
        message_id="xss1",
        primary_category=PrimaryCategory.PERSONAL_CONVERSATIONS,
        confidence=0.5,
        summary="Attenzione a <b>tag</b> malevoli <img src=x onerror=alert(1)>",
        is_personal_urgent=False,
    )
    output = format_personal_alert(email, clf)
    assert "<script>" not in output
    assert "&lt;script&gt;alert('xss')&lt;/script&gt;" in output
    assert "&lt;img src=x onerror=alert(1)&gt;" in output


def test_format_personal_alert_without_link():
    """Suppresses Gmail web link when include_link=False."""
    now = datetime(2026, 5, 1, 9, 0, tzinfo=timezone.utc)
    email = EmailMessage(
        id="msg123",
        thread_id="th123",
        sender="sender@example.com",
        recipient="francesco05.martiri@gmail.com",
        subject="Oggetto",
        snippet="Snippet",
        body_text="",
        date=now,
        label_ids=[],
        headers={},
    )
    output = format_personal_alert(email, include_link=False)
    assert "Apri in Gmail" not in output


# =====================================================================
# 5. PERIODIC DIGEST REPORT TESTS
# =====================================================================

def test_format_digest_report_complete():
    """Formats complete digest report with all sections populated."""
    stats = DigestWindowStats(
        window_start_timestamp=1761912000,
        window_end_timestamp=1761998400,
        promotions_neutralized=24,
        personal_messages=2,
        transactional_messages=3,
    )
    personal = [
        {"sender": "Mario Rossi <mario@test.com>", "subject": "Bozza contratto", "summary": "Mario invia bozza"},
        {"sender": "Elena Bianchi <elena@test.com>", "subject": "Conferma presenza", "summary": "Elena ci sarà"},
    ]
    trans = [
        {"sender": "FinecoBank <noreply@fineco.it>", "subject": "Bonifico SEPA"},
        {"sender": "Amazon.it <order@amazon.it>", "subject": "Ordine spedito"},
        {"sender": "Enel Energia <info@enel.it>", "subject": "Bolletta web"},
    ]
    proposals = [
        CategoryApprovalRequest(
            category_slug="receipts_invoices",
            proposed_label_name="Ricevute e Fatture",
            description="Ricevute fiscali e fatture elettroniche",
            occurrence_count=4,
            window_days=7,
            sample_senders=["Amazon"],
            sample_subjects=["Fattura"],
            callback_approve="cat:app:receipts_invoices",
            callback_reject="cat:rej:receipts_invoices",
            formatted_html="<p>Test</p>",
        )
    ]

    report = format_digest_report(
        stats=stats,
        personal_items=personal,
        transactional_items=trans,
        proposals=proposals,
    )

    assert "📊 <b>Riepilogo Posta Elettronica — Ultimo Periodo</b>" in report
    assert "📉 <b>Promozioni Neutralizzate:</b> <b>24</b>" in report
    assert "👥 <b>Comunicazioni Personali (2):</b>" in report
    assert "Mario Rossi:</b> Bozza contratto" in report
    assert "🧾 <b>Notifiche Transazionali (3):</b>" in report
    assert "FinecoBank:</b> Bonifico SEPA" in report
    assert "💡 <b>Nuove Categorie Proposte:</b>" in report
    assert "Ricevute e Fatture" in report
    assert "receipts_invoices" in report
    assert "[<b>4</b> email]" in report


def test_format_digest_report_empty_state():
    """Formats empty placeholders when lists are empty."""
    report = format_digest_report(
        stats=None,
        personal_items=[],
        transactional_items=[],
        proposals=[],
        window_description="Oggi",
    )
    assert "<i>Intervallo: Oggi</i>" in report
    assert "📉 <b>Promozioni Neutralizzate:</b> <b>0</b>" in report
    assert "Nessuna nuova comunicazione personale" in report
    assert "Nessuna notifica transazionale rilevata" in report
    assert "Nessuna nuova categoria proposta in questo ciclo" in report


def test_format_digest_report_dict_stats():
    """Accepts plain dict for stats."""
    stats_dict = {
        "promotions_neutralized": 10,
        "personal_messages": 1,
        "transactional_messages": 2,
    }
    report = format_digest_report(stats=stats_dict)
    assert "<b>10</b> email segnate come già lette" in report


def test_format_digest_report_tuple_items():
    """Handles (EmailMessage, EmailClassificationResult) tuples."""
    now = datetime(2026, 5, 1, 9, 0, tzinfo=timezone.utc)
    msg = EmailMessage(
        id="1", thread_id="t1", sender="Piero <piero@test.com>", recipient="f@test.com",
        subject="Richiesta", snippet="Snippet", body_text="", date=now, label_ids=[], headers={},
    )
    clf = EmailClassificationResult(
        message_id="1",
        primary_category=PrimaryCategory.PERSONAL_CONVERSATIONS,
        confidence=0.9,
        summary="Piero chiede info",
    )
    report = format_digest_report(personal_items=[(msg, clf)])
    assert "Piero:</b> Richiesta" in report
    assert "Piero chiede info" in report


def test_format_digest_report_truncation_overflow():
    """Limits displayed items to max_items_per_section and shows overflow count."""
    trans = [{"sender": f"Srv {i} <s{i}@test.com>", "subject": f"Subj {i}"} for i in range(20)]
    report = format_digest_report(transactional_items=trans, max_items_per_section=15)
    assert "... e altre 5 notifiche transazionali." in report


# =====================================================================
# 6. STANDALONE PROPOSAL CARD TESTS
# =====================================================================

def test_format_category_proposal_card():
    """Formats standalone category proposal with samples and confirmation."""
    proposal = CategoryApprovalRequest(
        category_slug="viaggi_hotel",
        proposed_label_name="Viaggi e Hotel",
        description="Conferme prenotazioni voli ed hotel",
        occurrence_count=3,
        window_days=7,
        sample_senders=["Booking.com", "Ryanair"],
        sample_subjects=["Prenotazione hotel", "Carta d'imbarco"],
        callback_approve="cat:app:viaggi_hotel",
        callback_reject="cat:rej:viaggi_hotel",
        formatted_html="<p>Test</p>",
    )
    card = format_category_proposal(proposal)

    assert "💡 <b>Proposta Nuova Categoria Rilevata</b>" in card
    assert "Viaggi e Hotel" in card
    assert "<code>viaggi_hotel</code>" in card
    assert "Conferme prenotazioni voli ed hotel" in card
    assert "Booking.com:</i> Prenotazione hotel" in card
    assert "Desideri creare l'etichetta Gmail <b>Viaggi e Hotel</b>" in card


def test_format_category_proposal_singular_sample_subject():
    """Formats proposal having singular sample_subject."""
    prop = EmergingPatternProposal(
        category_slug="newsletter_tech",
        proposed_label_name="Newsletter Tech",
        description="Notizie sul mondo AI e Cloud",
        sample_subject="Weekly AI Digest #42",
    )
    card = format_category_proposal(prop)
    assert "Weekly AI Digest #42" in card
    assert "Newsletter Tech" in card


# =====================================================================
# 7. SAFE 4000-CHAR CHUNKING & HTML TAG BALANCING TESTS
# =====================================================================

def test_split_message_chunks_under_limit():
    """Short message returns single chunk untouched."""
    text = "Breve messaggio di prova."
    chunks = split_message_chunks(text, max_chars=4000)
    assert chunks == [text]


def test_split_message_chunks_exact_limit():
    """Exact 4000 characters returns single chunk."""
    text = "A" * 4000
    chunks = split_message_chunks(text, max_chars=4000)
    assert len(chunks) == 1
    assert chunks[0] == text


def test_split_message_chunks_paragraph_split():
    """Splits long message along paragraph boundary (\n\n)."""
    p1 = "Paragrafo 1: " + ("testo " * 600)
    p2 = "Paragrafo 2: " + ("altro " * 600)
    full_text = f"{p1}\n\n{p2}"

    chunks = split_message_chunks(full_text, max_chars=4000)
    assert len(chunks) >= 2
    for c in chunks:
        assert len(c) <= 4000


def test_split_message_chunks_protect_html_tags():
    """Never cuts inside an opening or closing HTML tag."""
    filler = "x" * 3800
    tag = "<b>Questo è testo in grassetto</b>"
    full_text = f"{filler}{tag}"

    chunks = split_message_chunks(full_text, max_chars=4000)
    for c in chunks:
        assert not re.search(r"<[^>]*$", c)
        assert not re.search(r"^[^<]*>", c)


def test_split_message_chunks_protect_html_entities():
    """Never cuts inside an entity like &amp; or &lt;."""
    filler = "x" * 3850
    entity = "&amp; altro testo"
    full_text = f"{filler}{entity}"

    chunks = split_message_chunks(full_text, max_chars=4000)
    for c in chunks:
        assert not re.search(r"&[a-zA-Z0-9#]+$", c)


def test_split_message_chunks_balance_tags():
    """Dynamically balances unclosed tags across chunk boundaries."""
    long_bold_content = "Parola " * 900
    full_text = f"<b>{long_bold_content}</b>"

    chunks = split_message_chunks(full_text, max_chars=4000)
    assert len(chunks) >= 2

    # Chunk 1 must be closed with </b>
    assert chunks[0].endswith("</b>")
    # Chunk 2 must be reopened with <b>
    assert chunks[1].startswith("<b>")
    # All chunks must be <= 4000 chars
    for c in chunks:
        assert len(c) <= 4000


def test_split_message_chunks_nested_tag_balancing():
    """Dynamically balances nested tags in reverse order."""
    inner = "Testo annidato " * 900
    full_text = f"<b><i><u>{inner}</u></i></b>"

    chunks = split_message_chunks(full_text, max_chars=4000)
    assert len(chunks) >= 2

    # Chunk 1 must end with </u></i></b>
    assert chunks[0].endswith("</u></i></b>")
    # Chunk 2 must start with <b><i><u>
    assert chunks[1].startswith("<b><i><u>")


def test_format_sender_empty():
    """Empty or None senders return fallback string."""
    assert format_sender("") == "Mittente sconosciuto"
    assert format_sender("   ") == "Mittente sconosciuto"
    assert format_sender(None) == "Mittente sconosciuto"


def test_format_personal_alert_no_summary_anywhere():
    """Tests fallback when summary, classification, and snippet are all absent."""
    now = datetime(2026, 5, 1, 9, 0, tzinfo=timezone.utc)
    email = EmailMessage(
        id="no_sum", thread_id="t1", sender="a@b.com", recipient="f@b.com",
        subject="Sub", snippet="", body_text="", date=now, label_ids=[], headers={},
    )
    res = format_personal_alert(email, classification=None, summary=None)
    assert "Nessuna sintesi disponibile." in res


def test_format_digest_report_proposals_without_count_and_dict():
    """Tests digest report proposals formatting for dict and proposals without count."""
    p_no_count = EmergingPatternProposal(
        category_slug="proposta_senza_count",
        proposed_label_name="Senza Count",
        description="Descrizione",
    )
    p_dict = {
        "category_slug": "dict_cat",
        "proposed_label_name": "Dict Cat",
        "description": "Dict Desc",
        "occurrence_count": 5,
    }
    p_dict_no_count = {
        "category_slug": "dict_cat2",
        "proposed_label_name": "Dict Cat 2",
        "description": "Dict Desc 2",
    }
    report = format_digest_report(proposals=[p_no_count, p_dict, p_dict_no_count])
    assert "Senza Count" in report
    assert "[<b>5</b> email]" in report
    assert "Dict Cat 2" in report


def test_format_category_proposal_dict():
    """Tests standalone proposal formatting with dict representation."""
    prop_dict = {
        "category_slug": "utenze_casa",
        "proposed_label_name": "Utenze Casa",
        "description": "Luce e Gas",
        "sample_senders": ["Enel", "Hera"],
        "sample_subjects": ["Bolletta Luce", "Fattura Gas"],
    }
    res = format_category_proposal(prop_dict)
    assert "Utenze Casa" in res
    assert "Enel:</i> Bolletta Luce" in res


def test_split_message_chunks_single_newline_and_space():
    """Tests fallback from paragraph boundary to single newline and space cut."""
    # Long text with only single newlines
    lines = ["Line " + str(i) + " " + ("data " * 15) for i in range(200)]
    text_nl = "\n".join(lines)
    chunks_nl = split_message_chunks(text_nl, max_chars=2000)
    assert len(chunks_nl) >= 2

    # Long text with only spaces
    words = ["word" + str(i) for i in range(1500)]
    text_sp = " ".join(words)
    chunks_sp = split_message_chunks(text_sp, max_chars=2000)
    assert len(chunks_sp) >= 2

    # Long unbroken string
    text_unbroken = "X" * 5000
    chunks_unbroken = split_message_chunks(text_unbroken, max_chars=2000)
    assert len(chunks_unbroken) >= 3
def test_split_message_chunks_pagination():
    """Adds pagination headers [Parte X/N] when add_pagination=True."""
    long_text = ("Linea di testo per superare il limite.\n" * 150)
    chunks = split_message_chunks(long_text, max_chars=2000, add_pagination=True)
    assert len(chunks) >= 2
    assert chunks[0].startswith(f"[Parte 1/{len(chunks)}]\n\n")
    assert chunks[1].startswith(f"[Parte 2/{len(chunks)}]\n\n")
    for c in chunks:
        assert len(c) <= 2000


# =====================================================================
# 11. INTERACTIVE KEYBOARDS & DUAL REPORT TESTS
# =====================================================================

def test_build_personal_alert_keyboard():
    """Builds interactive inline keyboard with Gmail web link and mark-as-read callback."""
    from mail_manager.telegram.formatter import build_personal_alert_keyboard

    kb = build_personal_alert_keyboard("msg_12345")
    assert "inline_keyboard" in kb
    buttons = kb["inline_keyboard"][0]
    assert len(buttons) == 2
    assert buttons[0]["text"] == "✉️ Apri in Gmail"
    assert "mail.google.com" in buttons[0]["url"]
    assert "msg_12345" in buttons[0]["url"]
    assert buttons[1]["text"] == "✅ Segna come Letta"
    assert buttons[1]["callback_data"] == "msg:read:msg_12345"


def test_build_report_keyboard():
    """Builds interactive keyboard for daily reports."""
    from mail_manager.telegram.formatter import build_report_keyboard

    kb = build_report_keyboard()
    assert "inline_keyboard" in kb
    buttons = kb["inline_keyboard"][0]
    assert len(buttons) == 2
    assert buttons[0]["text"] == "📬 Posta in Arrivo"
    assert "mail.google.com" in buttons[0]["url"]
    assert buttons[1]["text"] == "🔄 Sincronizza Ora"
    assert buttons[1]["callback_data"] == "bot:sync"


def test_format_morning_briefing_full():
    """Formats morning briefing card with inbox status, personal emails, discounts and auto-read."""
    from mail_manager.telegram.formatter import format_morning_briefing

    msg1 = EmailMessage(
        id="m1",
        thread_id="t1",
        sender="Gianluca <gianluca@example.com>",
        recipient="francesco@example.com",
        subject="Aggiornamento progetto",
        snippet="Ciao Francesco...",
        body_text="Ciao Francesco...",
        date=datetime.now(timezone.utc),
        label_ids=["INBOX"],
        headers={},
    )
    discounts = [
        {
            "sender": "Amazon Deals",
            "subject": "Offerte lampo del giorno",
            "summary": "Sconto 20% su elettronica con codice TECH20",
            "badge": "Sconto 20%",
        }
    ]
    auto_read = [
        {
            "sender": "Revolut",
            "subject": "Nuovo estratto conto mensile",
            "category": "Banca e Finanza",
        }
    ]

    report = format_morning_briefing(
        personal_items=[msg1],
        transactional_items=auto_read,
        discount_items=discounts,
        auto_read_items=auto_read,
    )
    assert "BUONGIORNO FRANCESCO" in report
    assert "Gianluca" in report
    assert "Aggiornamento progetto" in report
    assert "Revolut" in report
    # Dispersive discounts list must be absent from daily morning report
    assert "Amazon Deals" not in report
    assert "TECH20" not in report
    assert "━━━━━━━━━━━━━━━━━━━━" in report


def test_format_evening_report_full():
    """Formats evening wrap-up card with daily stats, neutralized items, proposals and discounts."""
    from mail_manager.telegram.formatter import format_evening_report

    stats = DigestWindowStats(
        promotions_neutralized=10,
        personal_messages=2,
        transactional_messages=3,
        window_start_timestamp=1700000000.0,
        window_end_timestamp=1700043200.0,
    )
    msg_pers = EmailMessage(
        id="m_pers",
        thread_id="t_pers",
        sender="Avvocato <studio@legale.it>",
        recipient="francesco@example.com",
        subject="Documento urgente",
        snippet="In allegato la pratica",
        body_text="In allegato la pratica",
        date=datetime.now(timezone.utc),
        label_ids=["INBOX"],
        headers={},
    )
    proposals = [
        EmergingPatternProposal(
            category_slug="servizi_cloud",
            proposed_label_name="Servizi Cloud",
            description="Fatture e alert cloud",
        )
    ]
    discounts = [
        {
            "sender": "Zalando Privé",
            "subject": "Mid Season Sale -30%",
            "summary": "Sconti speciali fino a mezzanotte",
            "badge": "Sconto 30%",
        }
    ]

    report = format_evening_report(
        stats=stats,
        personal_items=[msg_pers],
        proposals=proposals,
        discount_items=discounts,
        auto_read_items=[{"sender": "Newsletter", "subject": "Daily Tech", "category": "Newsletter"}],
    )
    assert "BUONASERA FRANCESCO" in report
    assert "10</b> email segnate come già lette" in report
    assert "Avvocato" in report
    assert "Documento urgente" in report
    assert "Servizi Cloud" in report
    # Discounts list must not be present in evening report (reserved for weekly recap)
    assert "Zalando Privé" not in report
    assert "Mid Season Sale" not in report


def test_format_weekly_promotions_summary_max_10_lines():
    """Weekly promotions summary must strictly not exceed 10 lines and follow target structure."""
    from mail_manager.telegram.formatter import format_weekly_promotions_summary

    items = [
        {"brand": "Amazon", "offer": "20% di sconto su elettronica", "badge": "Sconto 20%"},
        {"brand": "Zalando", "offer": "Mid season sale fino a mezzanotte", "badge": "Saldi"},
        {"brand": "Unieuro", "offer": "Sconto IVA su grandi elettrodomestici", "badge": "-22%"},
        {"brand": "Decathlon", "offer": "Spedizione gratuita su tutta la collezione"},
        {"brand": "Extra Brand", "offer": "Questa offerta deve essere esclusa per limite 10 righe"},
    ]

    summary = format_weekly_promotions_summary(items)
    lines = summary.splitlines()

    # Hard constraint: strictly <= 10 lines
    assert len(lines) <= 10, f"Expected <= 10 lines, got {len(lines)}: {lines}"
    assert "RECAP SETTIMANALE PROMO" in summary
    assert "Amazon" in summary
    assert "Zalando" in summary
    assert "Unieuro" in summary
    assert "Decathlon" in summary
    assert "Extra Brand" not in summary
    assert "Tutte le relative email restano archiviate nell'etichetta dedicata." in summary


def test_format_weekly_promotions_summary_empty():
    """Weekly summary handles empty items gracefully within <= 10 lines."""
    from mail_manager.telegram.formatter import format_weekly_promotions_summary

    summary = format_weekly_promotions_summary([])
    lines = summary.splitlines()
    assert len(lines) <= 10
    assert "Nessuna offerta commerciale archiviata" in summary




