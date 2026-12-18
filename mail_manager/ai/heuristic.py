"""Deterministic MIME and RFC 2822 heuristic fallback classifier.

Provides offline, rule-based classification into primary categories:
- promotions_discounts
- personal_conversations
- transactional_notifications
- other

Used for unit testing, offline development, and zero-cost fallback when
GEMINI_API_KEY is unset or Gemini API limits (HTTP 429) are exhausted.
"""

from __future__ import annotations

import email.utils
import logging
import re
from typing import Optional

from mail_manager.ai.models import (
    EmailClassificationResult,
    PrimaryCategory,
)
from mail_manager.gmail.models import EmailMessage

logger = logging.getLogger(__name__)


class HeuristicEmailClassifier:
    """Offline, deterministic MIME header and content analyzer."""

    # Stage 2: High-priority transactional keywords (Banking, Orders, Shipping, OTP)
    BANKING_KEYWORDS = [
        r"\bbonifico\b", r"\bcro\b", r"\biban\b", r"\baddebito\b", r"\baccredito\b",
        r"\bestratto conto\b", r"\bsaldo contabile\b", r"\bpagamento effettuato\b",
        r"\btransazione\b", r"\bricevuta di pagamento\b", r"\bfattura elettronica\b",
        r"\bfattura n\b", r"\bquietanza\b", r"\bricevuta bancaria\b",
    ]
    BANKING_DOMAINS = {
        "finecobank.com", "intesasanpaolo.com", "unicredit.eu", "bancobpm.it",
        "illimity.com", "ing.com", "bbva.it", "revolut.com", "paypal.com",
        "paypal.it", "poste.it",
    }

    ORDER_KEYWORDS = [
        r"\bconferma ordine\b", r"\briepilogo ordine\b", r"\border confirmation\b",
        r"\bdettagli dell'ordine\b", r"\border number\b", r"\bnumero ordine\b",
        r"\bconferma d'ordine\b", r"\border received\b",
        r"\bil tuo ordine\b", r"\bricevuta\b", r"\bconferma acquisto\b", r"\briepilogo acquisto\b",
    ]

    TRAVEL_BOOKING_KEYWORDS = [
        r"\bprenotazione\b", r"\bbigliett[oi]\b", r"\bvol[oi]\b", r"\bitinerary\b",
        r"\bbooking\b", r"\bpnr\b", r"\bhotel\b", r"\btreno\b", r"\bcheck-in\b",
        r"\bcarta d'imbarco\b", r"\bboarding pass\b",
    ]

    SHIPPING_KEYWORDS = [
        r"\bspedizione\b", r"\bpacco in consegna\b", r"\btraccia spedizione\b",
        r"\btracking\b", r"\bconsegna prevista\b", r"\britiro pacco\b",
        r"\bin transito\b", r"\bè stat[ao] spedit[ao]\b", r"\bspedit[ao]\b",
    ]
    COURIER_DOMAINS = {
        "brt.it", "gls-italy.com", "dhl.com", "ups.com", "fedex.com",
        "posteitaliane.it", "tnt.it", "dpd.com",
    }

    SECURITY_OTP_KEYWORDS = [
        r"\bcodice di verifica\b", r"\bcodice di sicurezza\b", r"\bcodice otp\b",
        r"\b2fa\b", r"\btentativo di accesso\b", r"\bnuovo accesso\b",
        r"\bpassword dimenticata\b", r"\breimposta.*password\b",
        r"\bavviso di sicurezza\b", r"\bsecurity alert\b", r"\bcodice monouso\b",
    ]

    # Stage 3: Promotional keywords & domains
    PROMO_KEYWORDS = [
        r"\bscont[io]\b", r"\boffert[ae]\b", r"\bpromozion[ie]\b", r"\bsald[io]\b",
        r"\bcoupon\b", r"\bvoucher\b", r"\bspedizione gratuita\b", r"\b-\d+%\b",
        r"\bblack friday\b", r"\bcyber monday\b", r"\bnewsletter\b",
        r"\bapprofittane\b", r"\bimperdibile\b", r"\bcodice sconto\b",
        r"\besclusivo per te\b", r"\bcollection\b", r"\bnuovi arrivi\b",
        r"\bflash sale\b",
    ]
    COMMERCIAL_DOMAINS = {
        "zalando.it", "zalando-prive.it", "booking.com", "shein.com", "aliexpress.com",
        "temu.com", "ebay.it", "unieuro.it", "mediaworld.it", "yoox.com", "asos.com",
        "groupon.it", "tripadvisor.it", "privalia.it", "veepee.it",
    }
    PROMO_SENDERS = {
        "newsletter", "marketing", "promo", "promozioni", "offerte", "sales",
        "deals", "store", "shop", "news",
    }

    # Stage 4: Service / Automated senders
    SERVICE_SENDERS = {
        "noreply", "no-reply", "donotreply", "do-not-reply", "notifiche",
        "notification", "servizi", "serviziclienti", "supporto", "support",
        "billing", "alert", "alerts", "sicurezza", "ordini", "orders",
    }

    # Stage 5: Personal webmail domains
    PERSONAL_DOMAINS = {
        "gmail.com", "outlook.com", "outlook.it", "hotmail.com", "hotmail.it",
        "yahoo.it", "yahoo.com", "icloud.com", "me.com", "mac.com", "proton.me",
        "protonmail.com", "libero.it", "virgilio.it", "tiscali.it", "fastwebnet.it",
        "alice.it", "tin.it",
    }
    PERSONAL_GREETINGS = [
        r"\bciao\b", r"\bsalve\b", r"\bbuongiorno\b", r"\bbuonasera\b",
        r"\bcaro\b", r"\bcara\b", r"\ba presto\b", r"\bun abbraccio\b",
        r"\bfammi sapere\b", r"\bci vediamo\b", r"\bci sentiamo\b",
    ]
    URGENT_KEYWORDS = [
        r"\burgente\b", r"\bentro oggi\b", r"\bentro stasera\b", r"\bsubito\b",
        r"\bappena puoi\b", r"\bchiamami\b", r"\bemergenza\b", r"\bimportante\b",
    ]

    @classmethod
    def classify(cls, email_msg: EmailMessage) -> EmailClassificationResult:
        """Classifies a single EmailMessage into an EmailClassificationResult."""
        headers = {k.strip().lower(): str(v).strip() for k, v in (email_msg.headers or {}).items()}
        sender_raw = email_msg.sender or ""
        display_name, clean_email = email.utils.parseaddr(sender_raw)
        sender_email = clean_email.lower()
        sender_name = display_name.strip() or sender_email or "Mittente sconosciuto"

        local_part = sender_email.split("@")[0] if "@" in sender_email else ""
        domain = sender_email.split("@")[1] if "@" in sender_email else ""

        subject_lower = (email_msg.subject or "").lower()
        snippet_lower = (email_msg.snippet or "").lower()
        body_lower = (email_msg.body_text or "").lower()[:1500]
        text_corpus = f"{subject_lower} {snippet_lower} {body_lower}"

        has_unsubscribe = bool(headers.get("list-unsubscribe") or headers.get("list-unsubscribe-post"))
        precedence = headers.get("precedence", "").lower()
        is_bulk_precedence = precedence in {"bulk", "list", "junk"}
        auto_submitted = headers.get("auto-submitted", "").lower()
        is_auto_submitted = bool(auto_submitted and auto_submitted != "no")

        has_promo_kw = any(re.search(pat, subject_lower) for pat in cls.PROMO_KEYWORDS) or any(
            re.search(pat, text_corpus) for pat in cls.PROMO_KEYWORDS
        )
        is_promo_sender = any(p in local_part for p in cls.PROMO_SENDERS) or domain in cls.COMMERCIAL_DOMAINS
        is_personal_domain = domain in cls.PERSONAL_DOMAINS

        # -------------------------------------------------------------
        # STAGE 2: High-Priority Transactional Detection
        # (Takes priority over bulk/unsubscribe to protect orders & bank alerts)
        # -------------------------------------------------------------
        # 2A: Banking & Financial Transactions
        has_banking_kw = any(re.search(pat, text_corpus) for pat in cls.BANKING_KEYWORDS)
        if has_banking_kw or domain in cls.BANKING_DOMAINS:
            banking_promo_kw = (
                "guadagna",
                "invita",
                "inizia a investire",
                "revpoints",
                "ringraziamento premium",
                "come ottenere 12 mesi",
                "trasforma gli investimenti",
            )
            if domain in cls.BANKING_DOMAINS and not has_banking_kw and any(k in subject_lower for k in banking_promo_kw):
                return cls._build_result(
                    email_msg=email_msg,
                    category=PrimaryCategory.PROMOTIONS_DISCOUNTS,
                    confidence=0.92,
                    reasoning=f"Promozione marketing da istituto finanziario ({domain}) rilevata nell'oggetto.",
                    sender_label=sender_name,
                )
            return cls._build_result(
                email_msg=email_msg,
                category=PrimaryCategory.TRANSACTIONAL_NOTIFICATIONS,
                confidence=0.95,
                reasoning="Rilevata notifica bancaria o contabile con estremi operativi.",
                subtype="bancaria",
                sender_label=sender_name,
            )

        # 2B: Security Alerts & Authentication OTP
        has_security_kw = any(re.search(pat, text_corpus) for pat in cls.SECURITY_OTP_KEYWORDS)
        if has_security_kw:
            return cls._build_result(
                email_msg=email_msg,
                category=PrimaryCategory.TRANSACTIONAL_NOTIFICATIONS,
                confidence=0.95,
                reasoning="Rilevato codice di verifica, avviso di sicurezza o credenziali di accesso.",
                subtype="sicurezza",
                sender_label=sender_name,
            )

        # 2C: E-Commerce Order Confirmation
        has_order_kw = any(re.search(pat, subject_lower) for pat in cls.ORDER_KEYWORDS)
        if (
            has_order_kw
            and not any(re.search(pat, subject_lower) for pat in cls.PROMO_KEYWORDS)
            and not (has_promo_kw and any(p in local_part for p in cls.PROMO_SENDERS))
        ):
            return cls._build_result(
                email_msg=email_msg,
                category=PrimaryCategory.TRANSACTIONAL_NOTIFICATIONS,
                confidence=0.92,
                reasoning="Rilevata conferma d'ordine o riepilogo acquisto e-commerce.",
                subtype="ordine",
                sender_label=sender_name,
            )

        # 2D: Courier & Shipping Tracking
        has_shipping_kw = any(re.search(pat, text_corpus) for pat in cls.SHIPPING_KEYWORDS)
        if has_shipping_kw and (domain in cls.COURIER_DOMAINS or "spediz" in subject_lower or "tracking" in subject_lower):
            return cls._build_result(
                email_msg=email_msg,
                category=PrimaryCategory.TRANSACTIONAL_NOTIFICATIONS,
                confidence=0.92,
                reasoning="Rilevato aggiornamento di spedizione o consegna corriere.",
                subtype="spedizione",
                sender_label=sender_name,
            )

        # 2E: Travel, Tickets, and Booking Confirmations
        has_travel_kw = any(re.search(pat, text_corpus) for pat in cls.TRAVEL_BOOKING_KEYWORDS)
        if (
            has_travel_kw
            and not (is_personal_domain and not has_unsubscribe and not is_auto_submitted)
            and not any(re.search(pat, subject_lower) for pat in cls.PROMO_KEYWORDS)
            and not (has_promo_kw and any(p in local_part for p in cls.PROMO_SENDERS))
        ):
            return cls._build_result(
                email_msg=email_msg,
                category=PrimaryCategory.TRANSACTIONAL_NOTIFICATIONS,
                confidence=0.92,
                reasoning="Rilevata conferma di viaggio, biglietto o prenotazione operativa.",
                subtype="prenotazione",
                sender_label=sender_name,
            )

        # -------------------------------------------------------------
        # STAGE 3: Promotional & Marketing Bulk Detection
        # -------------------------------------------------------------
        if (has_unsubscribe or is_bulk_precedence) and (has_promo_kw or is_promo_sender):
            return cls._build_result(
                email_msg=email_msg,
                category=PrimaryCategory.PROMOTIONS_DISCOUNTS,
                confidence=0.95,
                reasoning="Rilevati header massivi (List-Unsubscribe/Precedence) e contenuto commerciale promozionale.",
                sender_label=sender_name,
            )

        if is_promo_sender and has_promo_kw:
            return cls._build_result(
                email_msg=email_msg,
                category=PrimaryCategory.PROMOTIONS_DISCOUNTS,
                confidence=0.90,
                reasoning="Mittente commerciale e parole chiave di sconti/offerte nell'oggetto o testo.",
                sender_label=sender_name,
            )

        if is_bulk_precedence and has_promo_kw:
            return cls._build_result(
                email_msg=email_msg,
                category=PrimaryCategory.PROMOTIONS_DISCOUNTS,
                confidence=0.90,
                reasoning="Precedence bulk unitamente a parole chiave promozionali.",
                sender_label=sender_name,
            )

        # -------------------------------------------------------------
        # STAGE 4: Secondary Transactional / Operational Detection
        # -------------------------------------------------------------
        is_service_sender = any(s in local_part for s in cls.SERVICE_SENDERS)
        if (is_auto_submitted or is_service_sender) and not has_unsubscribe:
            return cls._build_result(
                email_msg=email_msg,
                category=PrimaryCategory.TRANSACTIONAL_NOTIFICATIONS,
                confidence=0.85,
                reasoning="Comunicazione automatizzata di servizio (auto-submitted o mittente no-reply operativo).",
                subtype="servizio",
                sender_label=sender_name,
            )

        # -------------------------------------------------------------
        # STAGE 5: Personal Conversations Detection
        # -------------------------------------------------------------
        is_personal_domain = domain in cls.PERSONAL_DOMAINS
        is_not_system = not is_service_sender and not is_promo_sender

        if is_personal_domain and is_not_system and not has_unsubscribe and not is_bulk_precedence:
            is_urgent = any(re.search(pat, text_corpus) for pat in cls.URGENT_KEYWORDS)
            return cls._build_result(
                email_msg=email_msg,
                category=PrimaryCategory.PERSONAL_CONVERSATIONS,
                confidence=0.85,
                reasoning=f"Mittente privato su dominio webmail ({domain}) privo di header massivi o marketing.",
                is_urgent=is_urgent,
                sender_label=sender_name,
            )

        # -------------------------------------------------------------
        # STAGE 6: Default Fallback (OTHER)
        # -------------------------------------------------------------
        return cls._build_result(
            email_msg=email_msg,
            category=PrimaryCategory.OTHER,
            confidence=0.50,
            reasoning="Nessun pattern determinante rilevato; assegnato alla categoria generica.",
            sender_label=sender_name,
        )

    @classmethod
    def classify_batch(cls, emails: list[EmailMessage]) -> list[EmailClassificationResult]:
        """Classifies a list of EmailMessages sequentially in memory."""
        return [cls.classify(msg) for msg in emails]

    @classmethod
    def _build_result(
        cls,
        email_msg: EmailMessage,
        category: PrimaryCategory,
        confidence: float,
        reasoning: str,
        sender_label: str,
        subtype: Optional[str] = None,
        is_urgent: bool = False,
    ) -> EmailClassificationResult:
        """Constructs an EmailClassificationResult with a deterministic Italian summary."""
        summary = cls._generate_summary(
            category=category,
            email_msg=email_msg,
            sender_label=sender_label,
            subtype=subtype,
            is_urgent=is_urgent,
        )

        return EmailClassificationResult(
            message_id=email_msg.id,
            primary_category=category,
            confidence=confidence,
            summary=summary,
            reasoning=reasoning,
            is_personal_urgent=is_urgent,
            emerging_proposal=None,
        )

    @classmethod
    def _generate_summary(
        cls,
        category: PrimaryCategory,
        email_msg: EmailMessage,
        sender_label: str,
        subtype: Optional[str] = None,
        is_urgent: bool = False,
    ) -> str:
        """Generates a clean 1-2 sentence Italian summary."""
        subject = (email_msg.subject or "(Nessun oggetto)").strip()
        snippet = (email_msg.snippet or email_msg.body_text or "").strip()
        # Clean snippet to first sentence or 80 chars
        snippet_clean = re.sub(r"\s+", " ", snippet)
        if len(snippet_clean) > 80:
            snippet_clean = snippet_clean[:77] + "..."

        if category == PrimaryCategory.PROMOTIONS_DISCOUNTS:
            match_pct = re.search(r"-\d+%", subject)
            if match_pct:
                res = f"Promozione commerciale con sconto {match_pct.group(0)} da {sender_label}: {subject}."
            else:
                res = f"Offerta promozionale da {sender_label}: {subject}."

        elif category == PrimaryCategory.PERSONAL_CONVERSATIONS:
            urgent_prefix = "[URGENTE] " if is_urgent else ""
            if snippet_clean:
                res = f"{urgent_prefix}Messaggio personale da {sender_label} su '{subject}'. Anteprima: {snippet_clean}"
            else:
                res = f"{urgent_prefix}Messaggio personale da {sender_label}: {subject}."

        elif category == PrimaryCategory.TRANSACTIONAL_NOTIFICATIONS:
            st = f" ({subtype})" if subtype else ""
            res = f"Notifica di servizio{st} da {sender_label}: {subject}."

        else:
            res = f"Comunicazione da {sender_label}: {subject}."

        if len(res) > 250:
            res = res[:247] + "..."
        return res
