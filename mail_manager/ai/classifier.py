"""CategorizationEngine: Gemini AI client, batching, rate-limiting, and heuristic fallback."""

from __future__ import annotations

import logging
import random
import threading
import time
from typing import Any, Optional

from mail_manager.ai.heuristic import HeuristicEmailClassifier
from mail_manager.ai.models import (
    BatchEmailClassificationResult,
    EmailClassificationResult,
)
from mail_manager.core.config import Settings, get_settings
from mail_manager.gmail.models import EmailMessage

logger = logging.getLogger(__name__)

# Import guard for google-genai SDK
try:
    from google import genai
    from google.genai import errors, types

    GENAI_AVAILABLE = True
except ImportError:  # pragma: no cover
    genai = None  # type: ignore
    errors = None  # type: ignore
    types = None  # type: ignore
    GENAI_AVAILABLE = False


SYSTEM_INSTRUCTION = """\
Sei il motore di classificazione e analisi email per la casella personale di Francesco (francesco05.martiri@gmail.com).
Il tuo compito è analizzare metadati, intestazioni e testo delle email in arrivo per classificarle in modo affidabile, deterministico e sintetico secondo lo schema JSON richiesto.

CRITERI DI CATEGORIZZAZIONE PRIMARIA:
1. `promotions_discounts`:
   - Newsletter commerciali, offerte promozionali, sconti percentuali, saldi, volantini digitali, coupon, annunci marketing.
   - Segnali determinanti: presenza di header 'List-Unsubscribe' o 'List-Unsubscribe-Post', 'Precedence: bulk/list', mittenti di marketing (promo@, newsletter@, sales@, info@), call-to-action d'acquisto.
2. `personal_conversations`:
   - Comunicazioni autentiche inviate direttamente da persone fisiche / privati (amici, familiari, colleghi, contatti personali).
   - Segnali determinanti: indirizzi mittente personali (@gmail.com, @yahoo.it, @icloud.com o domini diretti con nome e cognome), ASSENZA di header di invio di massa ('List-Unsubscribe', 'Precedence: bulk'), stile colloquiale/diretto, inviti sociali, saluti personali.
   - Regola d'oro: Se una persona reale scrive un messaggio a Francesco, questa è SEMPRE una 'personal_conversations'.
   - Imposta `is_personal_urgent = True` se il messaggio richiede una risposta immediata, propone un appuntamento a breve o tratta questioni tempo-sensibili.
3. `transactional_notifications`:
   - Notifiche operative di servizio: ricevute bancarie, conferme d'ordine e-commerce (Amazon, eBay, ecc.), aggiornamenti spedizione corrieri, codici OTP/2FA, avvisi di sicurezza account (Google, Apple, Microsoft), promemoria scadenze o appuntamenti automatici.
   - Segnali determinanti: mittenti di servizio (noreply@, notification@, service@, security@, alerts@), assenza di sconti o finalità pubblicitarie.
4. `other`:
   - Email che non rientrano chiaramente nelle prime 3 o che presentano un tema ricorrente autonomo distintivo (es. fatture commerciali elettroniche, tasse, bandi pubblici).

REGOLE PER IL RIASSUNTO (summary):
- Il riassunto DEVE essere in lingua italiana, chiaro e conciso (massimo 1-2 frasi).
- Per le conversazioni personali: indica chiaramente chi scrive e la richiesta o l'argomento trattato.
- Per le notifiche transazionali: specifica l'ente/servizio, la tipologia di operazione e gli estremi principali (importo, numero ordine, data).
- Per le promozioni: specifica il marchio/brand e la percentuale di sconto o il vantaggio principale.

SCOPERTA DI NUOVE CATEGORIE (emerging_proposal):
- Se un'email appartiene a un sottogruppo tematico ricorrente e utile ben definito al di fuori delle tre categorie primarie (es. 'Ricevute e Fatture', 'Viaggi e Prenotazioni', 'Corsi e Formazione'), compila il campo 'emerging_proposal'.
- NON proporre categorie ridondanti o già coperte da quelle primarie.
"""


class CategorizationEngine:
    """Production categorization engine integrating Gemini AI with resilient fallback."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        model_name: Optional[str] = None,
        batch_size: Optional[int] = None,
        min_request_interval: Optional[float] = None,
        max_retries: Optional[int] = None,
        temperature: Optional[float] = None,
        client: Optional[Any] = None,
        dry_run: Optional[bool] = None,
        registry: Optional[Any] = None,
        settings: Optional[Settings] = None,
    ) -> None:
        sett: Optional[Settings] = settings
        if sett is None:
            try:
                sett = get_settings()
            except Exception:
                sett = None

        import os

        if api_key is not None:
            self.api_key = api_key.strip() or None
        elif "GEMINI_API_KEY" in os.environ:
            self.api_key = os.environ["GEMINI_API_KEY"].strip() or None
        elif sett:
            self.api_key = sett.GEMINI_API_KEY
        else:
            self.api_key = None

        self.model_name = model_name or (sett.GEMINI_MODEL if sett else "gemini-3.5-flash-lite")
        self.batch_size = batch_size or (sett.GEMINI_BATCH_SIZE if sett else 15)
        self.min_request_interval = (
            min_request_interval
            if min_request_interval is not None
            else (sett.GEMINI_RATE_LIMIT_DELAY if sett else 4.1)
        )
        self.max_retries = (
            max_retries if max_retries is not None else (sett.GEMINI_MAX_RETRIES if sett else 4)
        )
        self.temperature = (
            temperature if temperature is not None else (sett.GEMINI_TEMPERATURE if sett else 0.1)
        )
        self.dry_run = dry_run if dry_run is not None else (sett.DRY_RUN if sett else False)
        self.registry = registry

        # Client initialization
        self._client = client
        if self._client is None and GENAI_AVAILABLE and self.api_key:
            try:
                self._client = genai.Client(api_key=self.api_key)
            except Exception as err:
                logger.warning("Failed to initialize genai.Client: %s", err)
                self._client = None

        self._has_gemini = self._client is not None
        self._last_request_time: float = 0.0
        self._lock = threading.Lock()

    def classify_email(self, email_msg: EmailMessage) -> EmailClassificationResult:
        """Classify a single email message."""
        results = self.classify_batch([email_msg])
        return results[0]

    def classify_batch(self, emails: list[EmailMessage]) -> list[EmailClassificationResult]:
        """Classify a list of email messages using batching and rate limiting."""
        if not emails:
            return []

        chunks = self._chunk_list(emails, self.batch_size)
        all_results: list[EmailClassificationResult] = []

        for chunk in chunks:
            chunk_results: Optional[list[EmailClassificationResult]] = None

            if self._has_gemini and not self.dry_run:
                try:
                    chunk_results = self._classify_chunk_with_gemini(chunk)
                except Exception as exc:
                    logger.warning(
                        "Gemini batch classification failed for %d emails: %s. Falling back to heuristic.",
                        len(chunk),
                        exc,
                    )
                    chunk_results = None

            if chunk_results is None:
                chunk_results = [HeuristicEmailClassifier.classify(em) for em in chunk]

            # Reconcile chunk results: verify every email in chunk has a result
            reconciled = self._reconcile_chunk(chunk, chunk_results)
            all_results.extend(reconciled)

        return all_results

    def _classify_chunk_with_gemini(
        self, chunk: list[EmailMessage]
    ) -> list[EmailClassificationResult]:
        """Send a chunk of emails to Gemini with structured output and rate-limit backoff."""
        prompt = self._format_batch_prompt(chunk)
        raw_json = self._call_gemini_with_retry(prompt)
        parsed = BatchEmailClassificationResult.model_validate_json(raw_json)
        return parsed.classifications

    def _call_gemini_with_retry(self, prompt: str) -> str:
        """Execute Gemini generate_content with rate limiting and exponential backoff on 429."""
        instruction = SYSTEM_INSTRUCTION
        if self.registry and hasattr(self.registry, "build_prompt_injection"):
            extra = self.registry.build_prompt_injection()
            if extra:
                instruction = f"{SYSTEM_INSTRUCTION}\n{extra}"

        attempt = 0
        while attempt <= self.max_retries:
            self._enforce_rate_limit()
            try:
                config = types.GenerateContentConfig(
                    system_instruction=instruction,
                    response_mime_type="application/json",
                    response_json_schema=BatchEmailClassificationResult.model_json_schema(),
                    temperature=self.temperature,
                    http_options=types.HttpOptions(timeout=45000),
                )
                response = self._client.models.generate_content(
                    model=self.model_name,
                    contents=prompt,
                    config=config,
                )
                if not response or not getattr(response, "text", None):
                    raise ValueError("Empty response received from Gemini API")
                return response.text

            except Exception as exc:
                is_rate_limit = False
                if errors and isinstance(exc, errors.APIError):
                    if getattr(exc, "code", None) == 429:
                        is_rate_limit = True
                if not is_rate_limit and ("429" in str(exc) or "ResourceExhausted" in str(exc)):
                    is_rate_limit = True

                if is_rate_limit and attempt < self.max_retries:
                    attempt += 1
                    sleep_time = min(60.0, (2.0 ** attempt) + random.uniform(0.1, 1.0))
                    logger.warning(
                        "Gemini rate limit 429 encountered (attempt %d/%d). Sleeping %.2fs...",
                        attempt,
                        self.max_retries,
                        sleep_time,
                    )
                    time.sleep(sleep_time)
                    continue

                # Unrecoverable error or retries exhausted
                raise

        raise RuntimeError("Exceeded maximum retries for Gemini API")

    def _enforce_rate_limit(self) -> None:
        """Ensure minimum interval between consecutive API calls."""
        if self.min_request_interval <= 0:
            return

        with self._lock:
            now = time.monotonic()
            elapsed = now - self._last_request_time
            if self._last_request_time > 0 and elapsed < self.min_request_interval:
                time.sleep(self.min_request_interval - elapsed)
            self._last_request_time = time.monotonic()

    @staticmethod
    def _chunk_list(items: list[Any], chunk_size: int) -> list[list[Any]]:
        """Split a list into chunks of at most chunk_size items."""
        return [items[i : i + chunk_size] for i in range(0, len(items), chunk_size)]

    @staticmethod
    def _format_batch_prompt(emails: list[EmailMessage]) -> str:
        """Format emails into a cleanly delimited text prompt."""
        parts = [
            f"Classifica le seguenti {len(emails)} email restituendo l'array JSON conforme allo schema.\n"
        ]
        for idx, email_msg in enumerate(emails, start=1):
            headers = email_msg.headers or {}
            unsub = headers.get("List-Unsubscribe") or headers.get("List-Unsubscribe-Post") or "Assente"
            precedence = headers.get("Precedence") or "Assente"
            body_preview = email_msg.body_text[:1500] if email_msg.body_text else email_msg.snippet
            date_str = email_msg.date.isoformat() if hasattr(email_msg.date, "isoformat") else str(email_msg.date)

            parts.append(
                f"--- INIZIO EMAIL #{idx} ---\n"
                f"ID: {email_msg.id}\n"
                f"Da: {email_msg.sender}\n"
                f"A: {email_msg.recipient}\n"
                f"Data: {date_str}\n"
                f"Oggetto: {email_msg.subject}\n"
                f"Header List-Unsubscribe: {unsub}\n"
                f"Header Precedence: {precedence}\n"
                f"Snippet: {email_msg.snippet}\n"
                f"Testo Corpo:\n{body_preview}\n"
                f"--- FINE EMAIL #{idx} ---\n"
            )
        return "\n".join(parts)

    @staticmethod
    def _reconcile_chunk(
        chunk: list[EmailMessage], results: list[EmailClassificationResult]
    ) -> list[EmailClassificationResult]:
        """Ensure every input email in the chunk has an exact matching result."""
        result_map = {r.message_id: r for r in results}
        final_list: list[EmailClassificationResult] = []

        for email_msg in chunk:
            if email_msg.id in result_map:
                final_list.append(result_map[email_msg.id])
            else:
                logger.warning(
                    "Message %s was missing from Gemini response; applying heuristic.",
                    email_msg.id,
                )
                final_list.append(HeuristicEmailClassifier.classify(email_msg))

        return final_list
