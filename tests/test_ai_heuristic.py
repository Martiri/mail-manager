"""Tests for deterministic heuristic email classifier and summary generator."""

from __future__ import annotations

from datetime import datetime, timezone
import time

from mail_manager.ai.heuristic import HeuristicEmailClassifier
from mail_manager.ai.models import PrimaryCategory
from mail_manager.gmail.models import EmailMessage


def test_heuristic_promotional_with_list_unsubscribe(sample_email_promo):
    """Promotional email with List-Unsubscribe classified as promotions_discounts."""
    result = HeuristicEmailClassifier.classify(sample_email_promo)
    assert result.primary_category == PrimaryCategory.PROMOTIONS_DISCOUNTS
    assert result.is_promotional is True
    assert result.confidence >= 0.88
    assert "promo" in result.summary.lower() or "sconto" in result.summary.lower() or "zalando" in result.summary.lower()


def test_heuristic_promotional_with_precedence_bulk():
    """Email with Precedence: bulk and discount keywords classified as promotions_discounts."""
    msg = EmailMessage(
        id="bulk_promo_01",
        thread_id="th_01",
        sender="Offerte Unieuro <offerte@unieuro.it>",
        recipient="francesco05.martiri@gmail.com",
        subject="Volantino Speciale: sconti fino al -50% su elettrodomestici",
        snippet="Scopri tutte le offerte del nuovo volantino.",
        body_text="Grandi saldi e sconti imperdibili su tutti i prodotti.",
        date=datetime.now(timezone.utc),
        label_ids=["INBOX", "UNREAD"],
        headers={"Precedence": "bulk"},
    )
    result = HeuristicEmailClassifier.classify(msg)
    assert result.primary_category == PrimaryCategory.PROMOTIONS_DISCOUNTS
    assert result.is_promotional is True
    assert "-50%" in result.summary


def test_heuristic_promotional_commercial_domains():
    """Commercial retail domains (Booking, Zalando) classified as promotions_discounts."""
    msg = EmailMessage(
        id="booking_01",
        thread_id="th_02",
        sender="Booking.com Deals <deals@booking.com>",
        recipient="francesco05.martiri@gmail.com",
        subject="Offerte hotel per il tuo prossimo weekend",
        snippet="Risparmia il 20% sul tuo soggiorno.",
        body_text="Trova sconti esclusivi per te.",
        date=datetime.now(timezone.utc),
        label_ids=["INBOX"],
        headers={},
    )
    result = HeuristicEmailClassifier.classify(msg)
    assert result.primary_category == PrimaryCategory.PROMOTIONS_DISCOUNTS


def test_heuristic_promotional_html_only():
    """HTML-only marketing newsletter without plain text classified as promotions_discounts."""
    msg = EmailMessage(
        id="html_promo_01",
        thread_id="th_03",
        sender="MediaWorld Newsletter <newsletter@mediaworld.it>",
        recipient="francesco05.martiri@gmail.com",
        subject="Black Friday in anticipo: coupon sconto esclusivo!",
        snippet="Apri l'email per visualizzare il coupon.",
        body_text="",
        date=datetime.now(timezone.utc),
        label_ids=["INBOX"],
        headers={"List-Unsubscribe": "<https://mediaworld.it/unsub>"},
    )
    result = HeuristicEmailClassifier.classify(msg)
    assert result.primary_category == PrimaryCategory.PROMOTIONS_DISCOUNTS


def test_heuristic_personal_conversations_gmail(sample_email_personal):
    """Direct friendly email from @gmail.com without bulk headers classified as personal."""
    result = HeuristicEmailClassifier.classify(sample_email_personal)
    assert result.primary_category == PrimaryCategory.PERSONAL_CONVERSATIONS
    assert result.is_personal is True
    assert result.confidence >= 0.85
    assert "mario rossi" in result.summary.lower()


def test_heuristic_personal_conversations_italian_isps():
    """Emails from Italian webmail providers (Libero, Virgilio) classified as personal."""
    for domain in ["libero.it", "virgilio.it", "tiscali.it", "fastwebnet.it"]:
        msg = EmailMessage(
            id=f"pers_{domain}",
            thread_id=f"th_{domain}",
            sender=f"Giuseppe Verdi <g.verdi@{domain}>",
            recipient="francesco05.martiri@gmail.com",
            subject="Aggiornamento sul progetto di giardinaggio",
            snippet="Ciao Francesco, ti andrebbe di fare due chiacchiere domani?",
            body_text="Ciao Francesco, come va? Fammi sapere se domani sei libero per un caffè.",
            date=datetime.now(timezone.utc),
            label_ids=["INBOX"],
            headers={},
        )
        result = HeuristicEmailClassifier.classify(msg)
        assert result.primary_category == PrimaryCategory.PERSONAL_CONVERSATIONS


def test_heuristic_personal_urgency_detection():
    """Personal email with urgency keywords sets is_personal_urgent=True."""
    msg = EmailMessage(
        id="pers_urgent_01",
        thread_id="th_urgent",
        sender="Luca Bianchi <luca.bianchi@gmail.com>",
        recipient="francesco05.martiri@gmail.com",
        subject="URGENTE: confermi la presenza stasera?",
        snippet="Chiamami appena puoi, è un'emergenza per la prenotazione del tavolo.",
        body_text="Ciao Francesco, per favore chiamami subito appena puoi per confermare i posti.",
        date=datetime.now(timezone.utc),
        label_ids=["INBOX"],
        headers={},
    )
    result = HeuristicEmailClassifier.classify(msg)
    assert result.primary_category == PrimaryCategory.PERSONAL_CONVERSATIONS
    assert result.is_personal_urgent is True
    assert "[URGENTE]" in result.summary


def test_heuristic_personal_no_false_positive_on_spam_gmail():
    """Email from @gmail.com that includes List-Unsubscribe is NOT personal."""
    msg = EmailMessage(
        id="spam_gmail_01",
        thread_id="th_spam",
        sender="Promozioni Varie <superpromozioni@gmail.com>",
        recipient="francesco05.martiri@gmail.com",
        subject="Grandi sconti su tutti i corsi online",
        snippet="Approfitta degli sconti promozionali.",
        body_text="Visita il nostro sito per accedere ai saldi.",
        date=datetime.now(timezone.utc),
        label_ids=["INBOX"],
        headers={"List-Unsubscribe": "<mailto:unsub@gmail.com>"},
    )
    result = HeuristicEmailClassifier.classify(msg)
    assert result.primary_category == PrimaryCategory.PROMOTIONS_DISCOUNTS


def test_heuristic_transactional_banking_bonifico(sample_email_bank):
    """FinecoBank / Intesa Sanpaolo bonifico SEPA notification classified as transactional."""
    result = HeuristicEmailClassifier.classify(sample_email_bank)
    assert result.primary_category == PrimaryCategory.TRANSACTIONAL_NOTIFICATIONS
    assert result.is_transactional is True
    assert result.confidence >= 0.90
    assert "bancaria" in result.summary.lower() or "operativa" in result.summary.lower()


def test_heuristic_transactional_otp_security_alert():
    """Security alert with OTP verification code classified as transactional."""
    msg = EmailMessage(
        id="otp_01",
        thread_id="th_otp",
        sender="Google Account <no-reply@accounts.google.com>",
        recipient="francesco05.martiri@gmail.com",
        subject="Nuovo accesso al tuo account Google",
        snippet="Codice di verifica di sicurezza: 489201. Non condividere questo codice OTP con nessuno.",
        body_text="Abbiamo rilevato un nuovo accesso. Il tuo codice di sicurezza 2FA è 489201.",
        date=datetime.now(timezone.utc),
        label_ids=["INBOX"],
        headers={"Auto-Submitted": "auto-generated"},
    )
    result = HeuristicEmailClassifier.classify(msg)
    assert result.primary_category == PrimaryCategory.TRANSACTIONAL_NOTIFICATIONS
    assert "sicurezza" in result.summary.lower() or "notifica" in result.summary.lower()


def test_heuristic_transactional_order_confirmation():
    """E-commerce order confirmation classified as transactional."""
    msg = EmailMessage(
        id="order_01",
        thread_id="th_order",
        sender="Amazon.it <ordini@amazon.it>",
        recipient="francesco05.martiri@gmail.com",
        subject="Conferma ordine #408-1928374-9182736",
        snippet="Grazie per il tuo acquisto. Il tuo ordine è stato ricevuto.",
        body_text="Riepilogo dell'ordine: consegna prevista giovedì 12 novembre.",
        date=datetime.now(timezone.utc),
        label_ids=["INBOX"],
        headers={},
    )
    result = HeuristicEmailClassifier.classify(msg)
    assert result.primary_category == PrimaryCategory.TRANSACTIONAL_NOTIFICATIONS
    assert "ordine" in result.summary.lower()


def test_heuristic_transactional_priority_over_unsubscribe():
    """Order confirmation containing unsubscribe link must remain transactional (conflict resolution)."""
    msg = EmailMessage(
        id="order_unsub_01",
        thread_id="th_order_unsub",
        sender="Amazon.it <auto-confirm@amazon.it>",
        recipient="francesco05.martiri@gmail.com",
        subject="Conferma d'ordine per il tuo recente acquisto",
        snippet="Dettagli dell'ordine e ricevuta di pagamento.",
        body_text="Grazie per il tuo ordine. Puoi gestire le notifiche tramite il link di cancellazione sottostante.",
        date=datetime.now(timezone.utc),
        label_ids=["INBOX"],
        headers={"List-Unsubscribe": "<https://amazon.it/notifications/unsub>"},
    )
    result = HeuristicEmailClassifier.classify(msg)
    # MUST be transactional, never neutralized as promo!
    assert result.primary_category == PrimaryCategory.TRANSACTIONAL_NOTIFICATIONS
    assert result.is_transactional is True


def test_heuristic_transactional_courier_shipping():
    """Courier tracking update classified as transactional."""
    msg = EmailMessage(
        id="ship_01",
        thread_id="th_ship",
        sender="BRT Corriere Espresso <notifiche@brt.it>",
        recipient="francesco05.martiri@gmail.com",
        subject="Pacco in consegna per la tua spedizione",
        snippet="Il tuo pacco è in transito con tracking #BRT998877.",
        body_text="Consegna prevista entro le 18:00 del giorno lavorativo.",
        date=datetime.now(timezone.utc),
        label_ids=["INBOX"],
        headers={"Auto-Submitted": "auto-generated"},
    )
    result = HeuristicEmailClassifier.classify(msg)
    assert result.primary_category == PrimaryCategory.TRANSACTIONAL_NOTIFICATIONS
    assert "spedizione" in result.summary.lower() or "notifica" in result.summary.lower()


def test_heuristic_fallback_other():
    """Ambiguous email without identifiable signals falls back to other."""
    msg = EmailMessage(
        id="other_01",
        thread_id="th_other",
        sender="Avviso Amministrativo <info@condominio-marconi.it>",
        recipient="francesco05.martiri@gmail.com",
        subject="Verbale assemblea straordinaria dei condomini",
        snippet="In allegato il verbale della seduta del mese scorso.",
        body_text="Gentili condomini, trasmettiamo in allegato il documento relativo all'assemblea.",
        date=datetime.now(timezone.utc),
        label_ids=["INBOX"],
        headers={},
    )
    result = HeuristicEmailClassifier.classify(msg)
    assert result.primary_category == PrimaryCategory.OTHER
    assert result.confidence == 0.50
    assert "comunicazione" in result.summary.lower()


def test_heuristic_empty_body_and_snippet():
    """Email with empty body and snippet handled safely without exception."""
    msg = EmailMessage(
        id="empty_01",
        thread_id="th_empty",
        sender="test@unknown-domain.com",
        recipient="francesco05.martiri@gmail.com",
        subject="Test oggetto",
        snippet="",
        body_text="",
        date=datetime.now(timezone.utc),
        label_ids=[],
        headers={},
    )
    result = HeuristicEmailClassifier.classify(msg)
    assert result.primary_category == PrimaryCategory.OTHER
    assert len(result.summary) > 0


def test_heuristic_missing_headers_dictionary():
    """Email with None or empty headers handled safely without KeyError."""
    msg = EmailMessage(
        id="no_headers_01",
        thread_id="th_no_headers",
        sender="franco@gmail.com",
        recipient="francesco05.martiri@gmail.com",
        subject="Nessun header presente",
        snippet="Messaggio di test",
        body_text="Test corpo",
        date=datetime.now(timezone.utc),
        label_ids=[],
        headers={},
    )
    result = HeuristicEmailClassifier.classify(msg)
    assert result.primary_category == PrimaryCategory.PERSONAL_CONVERSATIONS


def test_heuristic_summary_italian_syntax_and_length(sample_email_personal):
    """Verify generated summary is in Italian, non-empty, and under 250 characters."""
    result = HeuristicEmailClassifier.classify(sample_email_personal)
    assert isinstance(result.summary, str)
    assert len(result.summary) > 0
    assert len(result.summary) <= 250
    assert result.summary.endswith(".")


def test_heuristic_classify_batch_preserves_order(
    sample_email_promo, sample_email_personal, sample_email_bank
):
    """classify_batch preserves exact input order and returns matching message_ids."""
    batch_input = [sample_email_promo, sample_email_personal, sample_email_bank]
    results = HeuristicEmailClassifier.classify_batch(batch_input)
    assert len(results) == 3
    assert results[0].message_id == sample_email_promo.id
    assert results[1].message_id == sample_email_personal.id
    assert results[2].message_id == sample_email_bank.id


def test_heuristic_offline_performance_benchmark(sample_email_promo, sample_email_personal):
    """Classifying 100 emails completes in under 100ms with zero network operations."""
    emails = [sample_email_promo if i % 2 == 0 else sample_email_personal for i in range(100)]
    start = time.perf_counter()
    results = HeuristicEmailClassifier.classify_batch(emails)
    duration = time.perf_counter() - start

    assert len(results) == 100
    assert duration < 0.1, f"Batch heuristic classification took {duration:.4f}s, expected < 0.1s"
