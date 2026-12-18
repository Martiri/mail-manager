"""End-to-End Mail Processing Pipeline.

Connects GmailClient, CategorizationEngine, CategoryDiscoveryTracker,
StateManager, and TelegramNotifier.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
import time
from typing import Any, Optional

from mail_manager.ai.classifier import CategorizationEngine
from mail_manager.ai.discovery import (
    ApprovedCategoriesRegistry,
    CategoryApprovalRequest,
    CategoryDiscoveryTracker,
)
from mail_manager.ai.models import (
    EmailClassificationResult,
    EmergingPatternProposal,
    PrimaryCategory,
)
from mail_manager.core.config import Settings, get_settings
from mail_manager.core.state import StateManager
from mail_manager.gmail.client import GmailClient
from mail_manager.gmail.models import EmailMessage
from mail_manager.telegram.bot import TelegramNotifier
from mail_manager.telegram.callback import process_telegram_callback_update

logger = logging.getLogger("mail_manager.pipeline")


@dataclass
class PipelineRunSummary:
    """Summary metrics produced by a pipeline execution cycle."""

    fetched_count: int = 0
    processed_count: int = 0
    skipped_duplicate_count: int = 0
    promotions_neutralized: int = 0
    personal_detected: int = 0
    transactional_detected: int = 0
    other_detected: int = 0
    personal_alerts_sent: int = 0
    proposals_triggered: int = 0
    digest_sent: bool = False
    dry_run: bool = False
    personal_items: list[dict[str, Any]] = field(default_factory=list)
    transactional_items: list[dict[str, Any]] = field(default_factory=list)
    promo_discount_items: list[dict[str, Any]] = field(default_factory=list)
    promo_newsletter_items: list[dict[str, Any]] = field(default_factory=list)
    auto_read_items: list[dict[str, Any]] = field(default_factory=list)
    proposals: list[EmergingPatternProposal] = field(default_factory=list)


def extract_discount_info(msg: EmailMessage, summary_text: str) -> tuple[bool, str]:
    """Determines if an email offers a concrete discount/bonus/sale and extracts the offer highlight."""
    import re

    combined = f"{msg.subject} {msg.snippet} {summary_text}"
    lower = combined.lower()

    # Check explicit discount/bonus patterns
    pct_match = re.search(r"(-?\b\d{1,2}\s*%(\s*di\s*sconto)?)", combined, re.IGNORECASE)
    eur_match = re.search(r"(\b\d+(?:[.,]\d{1,2})?\s*€)", combined)
    code_match = re.search(
        r"(?:codice|coupon|promo\s*code|voucher)[:\s]+([A-Z0-9_-]{4,20})",
        combined,
        re.IGNORECASE,
    )
    free_months = re.search(r"(\b\d+\s*mesi\s+di\s+\w+)", combined, re.IGNORECASE)

    discount_keywords = (
        "sconto",
        "sconti",
        "saldo",
        "saldi",
        "coupon",
        "buono",
        "voucher",
        "guadagna",
        "cashback",
        "omaggio",
        "in regalo",
        "offerta",
        "offerte",
        "promo",
        "risparmia",
        "black friday",
        "cyber monday",
        "offerti da noi",
    )
    has_kw = any(k in lower for k in discount_keywords)

    # Exclude pure receipts/invoices from being treated as usable discounts
    if any(x in lower for x in ("ricevuta dell'ordine", "riepilogo del tuo acquisto", "accesso da un nuovo")):
        return False, ""

    badges: list[str] = []
    if pct_match:
        badges.append(f"🏷 Sconto {pct_match.group(1).strip()}")
    if eur_match and any(w in lower for w in ("guadagna", "sconto", "buono", "regalo", "bonus", "risparmia", "premio", "offert")):
        badges.append(f"💶 Valore/Bonus {eur_match.group(1).strip()}")
    if free_months:
        badges.append(f"🎁 {free_months.group(1).strip()}")
    if code_match:
        badges.append(f"🔑 Codice: {code_match.group(1).strip().upper()}")

    if badges:
        return True, " | ".join(badges)
    if has_kw:
        return True, "🎁 Offerta / Promozione attiva"
    return False, ""


class MailPipeline:
    """Orchestrates email fetching, AI classification, Gmail actions, and Telegram notifications."""

    def __init__(
        self,
        settings: Optional[Settings] = None,
        gmail_client: Optional[GmailClient] = None,
        classifier: Optional[CategorizationEngine] = None,
        discovery_tracker: Optional[CategoryDiscoveryTracker] = None,
        state_manager: Optional[StateManager] = None,
        notifier: Optional[TelegramNotifier] = None,
        dry_run: Optional[bool] = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.dry_run = dry_run if dry_run is not None else self.settings.DRY_RUN

        self.state_manager = state_manager or StateManager(
            state_file=self.settings.get_state_path()
        )
        state_dir = self.settings.get_state_path().parent

        self.registry = ApprovedCategoriesRegistry(
            registry_file=state_dir / "approved_categories.json"
        )
        self.discovery_tracker = discovery_tracker or CategoryDiscoveryTracker(
            state_file=state_dir / "emerging_clusters.json",
            registry=self.registry,
            recurrence_threshold=self.settings.RECURRENCE_THRESHOLD,
        )
        self.classifier = classifier or CategorizationEngine(
            api_key=self.settings.GEMINI_API_KEY,
            model_name=self.settings.GEMINI_MODEL,
            batch_size=self.settings.GEMINI_BATCH_SIZE,
            min_request_interval=self.settings.GEMINI_RATE_LIMIT_DELAY,
            max_retries=self.settings.GEMINI_MAX_RETRIES,
            temperature=self.settings.GEMINI_TEMPERATURE,
            dry_run=self.dry_run,
            registry=self.registry,
            settings=self.settings,
        )
        if gmail_client is not None:
            self.gmail = gmail_client
        elif self.settings.is_imap_mode:
            from mail_manager.gmail.imap_client import ImapGmailClient

            self.gmail = ImapGmailClient(
                user_email=self.settings.GMAIL_USER,
                app_password=self.settings.GMAIL_APP_PASSWORD,
                dry_run=self.dry_run,
            )
        else:
            self.gmail = GmailClient(
                user_email=self.settings.GMAIL_USER,
                dry_run=self.dry_run,
            )
        self.notifier = notifier or TelegramNotifier(settings=self.settings)
        from mail_manager.core.daily_log import DailyLog

        self.daily_log = DailyLog(state_dir / "daily_log.json")
        self.weekly_promotions_path = state_dir / "weekly_promotions.json"

    def ensure_authenticated(self) -> None:
        """Authenticates GmailClient if not already connected."""
        if self.gmail.service is None:
            if hasattr(self.gmail, "app_password"):
                self.gmail.authenticate()
            else:
                self.gmail.authenticate(
                    credentials_path=self.settings.get_credentials_path(),
                    token_path=self.settings.get_token_path(),
                )
            self.gmail.verify_account(self.settings.GMAIL_USER)

    def poll_and_process_callbacks(self) -> int:
        """Polls Telegram getUpdates for inline button clicks (Approve/Reject new category)."""
        self.ensure_authenticated()
        processed = 0
        try:
            resp = self.notifier.client._post_request("getUpdates", {"timeout": 1})
            updates = resp.get("result") or []
            highest_update_id: Optional[int] = None
            for upd in updates:
                uid = upd.get("update_id")
                if isinstance(uid, int):
                    highest_update_id = max(highest_update_id or uid, uid)
                if "callback_query" in upd:
                    res_text = process_telegram_callback_update(
                        update=upd,
                        gmail_client=self.gmail,
                        tracker=self.discovery_tracker,
                        bot_client=self.notifier.client,
                    )
                    if res_text:
                        processed += 1
                        logger.info("Processed callback: %s", res_text)
                        self.notifier.client.send_message(text=f"<b>{res_text}</b>", parse_mode="HTML")
            if highest_update_id is not None and not self.dry_run:
                self.notifier.client._post_request(
                    "getUpdates", {"offset": highest_update_id + 1, "timeout": 0}
                )
        except Exception as err:
            logger.warning("Error polling Telegram callback updates: %s", err)
        return processed

    @staticmethod
    def _match_approved_category_slug(msg: EmailMessage) -> Optional[str]:
        """Deterministically maps known sender/subject patterns to approved custom category slugs."""
        sender_l = (msg.sender or "").lower()
        subj_l = (msg.subject or "").lower()
        snip_l = (msg.snippet or "").lower()

        if any(k in sender_l or k in subj_l for k in ("csp2", "castel san pietro 2", "luna piena", "castori", "agesci", "assemblea di gruppo")):
            return "scout_agesci"
        if "subito.it" in sender_l:
            return "subito_mercatino"
        if any(k in sender_l or k in subj_l or k in snip_l for k in ("fascicolo sanitario", "fse", "cieid", "poligrafico", "google health")):
            return "salute_pa"
        if any(k in sender_l or k in subj_l or k in snip_l for k in ("unibo.it", "er.go", "er-go", "di sante")):
            return "unibo_ergo"
        if "unaparolaalgiorno" in sender_l or "una parola al giorno" in sender_l:
            return "parola_del_giorno"
        if any(k in sender_l for k in ("revolut.com", "paypal.", "unicredit.", "traderepublic.", "finecobank.", "intesa", "satispay")):
            return "banche_finanza"
        return None

    @staticmethod
    def _is_kept_in_inbox(msg: EmailMessage, cat: Any, matched_slug: Optional[str] = None) -> bool:
        """Determines if a message must stay in INBOX (personal conversations and Una Parola al Giorno)."""
        from mail_manager.ai.models import PrimaryCategory

        if cat == PrimaryCategory.PERSONAL_CONVERSATIONS:
            return True
        if matched_slug == "parola_del_giorno":
            return True
        sender_l = (msg.sender or "").lower()
        subj_l = (msg.subject or "").lower()
        if "unaparolaalgiorno" in sender_l or "una parola al giorno" in sender_l or "una parola al giorno" in subj_l:
            return True
        return False

    _GENERIC_DOMAINS = frozenset(
        {"gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "hotmail.it", "yahoo.com",
         "yahoo.it", "icloud.com", "libero.it", "live.com", "tiscali.it", "virgilio.it", "pec.it"}
    )

    def _heuristic_cluster_proposal(self, msg: EmailMessage) -> Optional[EmergingPatternProposal]:
        """Builds a per-sender-domain proposal so recurring unknown senders trigger the approval flow."""
        import re

        m = re.search(r"@([\w.-]+)", msg.sender or "")
        if not m:
            return None
        domain = m.group(1).lower()
        if domain in self._GENERIC_DOMAINS:
            return None
        parts = [p for p in domain.split(".") if p not in ("com", "it", "org", "net", "eu", "co", "mail", "email", "news", "info", "noreply")]
        base = parts[-1] if parts else domain.split(".")[0]
        slug = re.sub(r"[^a-z0-9]+", "_", base).strip("_")
        if len(slug) < 3:
            return None
        name = re.sub(r"<.*?>", "", msg.sender or "").strip(' "') or base
        label = name[:40].title() if name.lower() != msg.sender.lower() else base.title()
        return EmergingPatternProposal(
            category_slug=slug,
            proposed_label_name=label,
            description=f"Email ricorrenti da {domain}",
            sample_subject=msg.subject or "",
            suggested_action="apply_label_mark_read",
            confidence=0.7,
        )

    def run_cycle(
        self,
        bootstrap: bool = False,
        send_digest: bool = False,
        max_messages: Optional[int] = None,
        send_realtime_alerts: Optional[bool] = None,
        digest_type: str = "standard",
    ) -> PipelineRunSummary:
        """Executes a full synchronization, classification, and notification cycle."""
        self.ensure_authenticated()
        summary = PipelineRunSummary(dry_run=self.dry_run)

        state = self.state_manager.load()
        is_bootstrap = bootstrap or not state.bootstrap_completed

        if send_realtime_alerts is None:
            send_realtime_alerts = not is_bootstrap

        if is_bootstrap:
            logger.info("Running 30-day bootstrap scan (days=%d)...", self.settings.BOOTSTRAP_DAYS)
            messages = self.gmail.fetch_bootstrap_messages(days=self.settings.BOOTSTRAP_DAYS)
            profile = self.gmail.get_profile()
            latest_history_id = str(profile.get("historyId", ""))
        else:
            logger.info("Running incremental sync from historyId=%s...", state.last_history_id)
            messages, latest_history_id = self.gmail.fetch_incremental_messages(
                last_history_id=state.last_history_id,
                last_sync_timestamp=int(state.last_sync_timestamp) if state.last_sync_timestamp else None,
            )

        if max_messages is not None and max_messages > 0:
            messages = messages[:max_messages]

        summary.fetched_count = len(messages)

        unprocessed: list[EmailMessage] = []
        for msg in messages:
            if state.is_message_processed(msg.id):
                summary.skipped_duplicate_count += 1
            else:
                unprocessed.append(msg)

        if not unprocessed:
            logger.info("No new unprocessed messages to classify.")
            if not self.dry_run and latest_history_id:
                with self.state_manager.transaction() as st:
                    if is_bootstrap and not st.bootstrap_completed:
                        st.complete_bootstrap(latest_history_id)
                    else:
                        st.update_baseline(latest_history_id)
            if send_digest:
                self._send_digest(summary, digest_type=digest_type)
            return summary

        logger.info("Classifying %d messages via CategorizationEngine...", len(unprocessed))
        classifications = self.classifier.classify_batch(unprocessed)
        cls_by_id: dict[str, EmailClassificationResult] = {
            c.message_id: c for c in classifications
        }

        promo_ids_to_archive: list[str] = []
        auto_archive: dict[str, list[str]] = {}
        approval_requests: list[CategoryApprovalRequest] = []

        for msg in unprocessed:
            cls_res = cls_by_id.get(msg.id)
            if cls_res is None:
                continue

            summary.processed_count += 1
            cat = cls_res.primary_category

            matched_slug: Optional[str] = None
            if cls_res.emerging_proposal:
                matched_slug = cls_res.emerging_proposal.category_slug.strip().lower()
            elif cat != PrimaryCategory.PROMOTIONS_DISCOUNTS:
                matched_slug = self._match_approved_category_slug(msg)

            app_label: Optional[str] = None
            if matched_slug and self.registry.is_approved(matched_slug):
                app_cat = self.registry.get_category(matched_slug)
                if app_cat:
                    app_label = app_cat.label_name
                    if cat == PrimaryCategory.PERSONAL_CONVERSATIONS:
                        self.gmail.apply_personal_label(msg.id, label_name=app_label)

            if cat == PrimaryCategory.PROMOTIONS_DISCOUNTS:
                summary.promotions_neutralized += 1
                promo_ids_to_archive.append(msg.id)

                has_disc, badge = extract_discount_info(msg, cls_res.summary)
                item_dict = {
                    "sender": msg.sender,
                    "subject": msg.subject,
                    "summary": cls_res.summary,
                    "badge": badge,
                    "date": msg.date,
                }
                if has_disc:
                    summary.promo_discount_items.append(item_dict)
                else:
                    summary.promo_newsletter_items.append(item_dict)

                if not self.dry_run:
                    state.record_promotions_neutralized(1)
                    state.mark_message_processed(msg.id)

            elif cat == PrimaryCategory.PERSONAL_CONVERSATIONS:
                summary.personal_detected += 1
                self.gmail.apply_personal_label(
                    msg.id, label_name=self.settings.PERSONAL_LABEL_NAME
                )
                summary.personal_items.append(
                    {
                        "sender": msg.sender,
                        "subject": msg.subject,
                        "summary": cls_res.summary,
                        "date": msg.date,
                        "is_urgent": cls_res.is_personal_urgent,
                    }
                )
                if send_realtime_alerts:
                    if self.notifier.send_immediate_alert(msg, cls_res):
                        summary.personal_alerts_sent += 1
                if not self.dry_run:
                    state.record_personal_message(msg.id)

            else:
                is_tx = cat == PrimaryCategory.TRANSACTIONAL_NOTIFICATIONS
                if is_tx:
                    summary.transactional_detected += 1
                    summary.transactional_items.append(
                        {
                            "sender": msg.sender,
                            "subject": msg.subject,
                            "summary": cls_res.summary,
                            "date": msg.date,
                        }
                    )
                else:
                    summary.other_detected += 1
                if not self.dry_run:
                    if is_tx:
                        state.record_transactional_message(msg.id)
                    else:
                        state.record_other_message(msg.id)

                # Non-urgent: mark read, remove from INBOX, keep only in a dedicated label.
                target_label = "Notifiche & Servizi" if is_tx else "Altre Email"
                if not app_label and not cls_res.emerging_proposal:
                    heur = self._heuristic_cluster_proposal(msg)
                    if heur is not None:
                        approved = self.registry.get_category(heur.category_slug)
                        if approved:
                            app_label = approved.label_name
                        else:
                            cls_res = cls_res.model_copy(update={"emerging_proposal": heur})
                if app_label:
                    target_label = app_label
                if self._is_kept_in_inbox(msg, cat, matched_slug):
                    self.gmail.apply_personal_label(msg.id, label_name=target_label)
                    logger.info("Email '%s' (%s) mantenuta in INBOX non letta (etichetta: %s)", msg.subject, msg.sender, target_label)
                elif not cls_res.is_personal_urgent:
                    auto_archive.setdefault(target_label, []).append(msg.id)
                    summary.auto_read_items.append(
                        {
                            "sender": msg.sender,
                            "subject": msg.subject,
                            "summary": cls_res.summary,
                            "label": target_label,
                            "date": msg.date,
                        }
                    )

            if cls_res.emerging_proposal:
                summary.proposals.append(cls_res.emerging_proposal)
                req = self.discovery_tracker.process_proposal(msg, cls_res.emerging_proposal)
                if req is not None:
                    approval_requests.append(req)

        # Archive promotions out of INBOX, mark as read, and label 'Promozioni & Sconti'
        if promo_ids_to_archive:
            auto_archive.setdefault("Promozioni & Sconti", []).extend(promo_ids_to_archive)
        for label_name, ids in auto_archive.items():
            if not ids:
                continue
            unique_ids = list(dict.fromkeys(ids))
            if hasattr(self.gmail, "archive_and_label_batch"):
                self.gmail.archive_and_label_batch(
                    unique_ids,
                    label_name=label_name,
                    chunk_size=self.settings.BATCH_MODIFY_LIMIT,
                )
            elif hasattr(self.gmail, "archive_and_label_promotions_batch"):
                self.gmail.archive_and_label_promotions_batch(
                    unique_ids,
                    label_name=label_name,
                    chunk_size=self.settings.BATCH_MODIFY_LIMIT,
                )
            else:
                self.gmail.mark_as_read_batch(unique_ids, chunk_size=self.settings.BATCH_MODIFY_LIMIT)

        if not self.dry_run and (
            summary.promo_discount_items or summary.promo_newsletter_items or summary.auto_read_items
        ):
            self.daily_log.append(
                promo_discount_items=summary.promo_discount_items,
                promo_newsletter_items=summary.promo_newsletter_items,
                auto_read_items=summary.auto_read_items,
            )
            promos_to_log = summary.promo_discount_items + summary.promo_newsletter_items
            if promos_to_log:
                self.record_weekly_promotions(promos_to_log)

        for req in approval_requests:
            if self.notifier.send_category_proposal(req):
                summary.proposals_triggered += 1

        if not self.dry_run:
            if is_bootstrap and not state.bootstrap_completed:
                state.complete_bootstrap(latest_history_id)
            elif latest_history_id:
                state.update_baseline(latest_history_id)
            self.state_manager.save(state)

        if send_digest or is_bootstrap:
            self._send_digest(summary, digest_type=digest_type)

        return summary

    def sweep_inbox(self, days: int = 30, max_messages: int = 500) -> dict[str, int]:
        """Cleans up INBOX by archiving all non-personal, non-daily-word emails into their dedicated labels.

        Only authentic personal conversations and 'Una Parola al Giorno' remain in INBOX unread.
        All other emails (approved categories, promotions, notifications, services, other)
        are archived out of INBOX and marked as read.
        """
        self.ensure_authenticated()
        logger.info("Executing inbox sweep (days=%d, max_messages=%d)...", days, max_messages)

        if not self.gmail.service:
            return {}

        if hasattr(self.gmail, "fetch_inbox_messages"):
            messages = self.gmail.fetch_inbox_messages(days=days, max_messages=max_messages)
        elif hasattr(self.gmail, "app_password"):
            messages = self.gmail.fetch_bootstrap_messages(days=days, page_size=max_messages)
        else:
            query = f"in:inbox newer_than:{days}d"
            list_req = self.gmail.service.users().messages().list(
                userId=self.gmail.user_id, q=query, maxResults=max_messages
            )
            resp = self.gmail._execute(list_req)
            raw_msgs = resp.get("messages", [])
            if not raw_msgs:
                logger.info("Inbox sweep: no messages found in INBOX.")
                return {"personal_kept": 0, "parola_kept": 0}

            logger.info("Inbox sweep: inspecting %d messages currently in INBOX...", len(raw_msgs))

            # Batch fetch metadata in chunks of 25
            messages: list[EmailMessage] = []
            for chunk in [raw_msgs[i : i + 25] for i in range(0, len(raw_msgs), 25)]:
                batch_req = self.gmail.service.new_batch_http_request()
                chunk_parsed: list[EmailMessage] = []

                def _cb(request_id, response, exception):
                    if exception is None and response:
                        chunk_parsed.append(self.gmail._parse_message(response))

                for m in chunk:
                    req = self.gmail.service.users().messages().get(
                        userId=self.gmail.user_id, id=m["id"], format="metadata"
                    )
                    batch_req.add(req, callback=_cb)

                for attempt in range(5):
                    try:
                        batch_req.execute()
                        break
                    except Exception as err:
                        if "Quota exceeded" in str(err) or "rateLimit" in str(err):
                            delay = 15.0 * (attempt + 1)
                            logger.warning("Batch get hit rate limit (attempt %d/5), waiting %.1fs...", attempt + 1, delay)
                            time.sleep(delay)
                        else:
                            raise

                messages.extend(chunk_parsed)
                time.sleep(0.3)

        if not messages:
            logger.info("Inbox sweep: nessuna email trovata in INBOX da elaborare.")
            return {"personal_kept": 0, "parola_kept": 0}

        # Categorize and sort into label buckets
        buckets: dict[str, list[str]] = {}
        personal_ids: list[str] = []
        personal_to_label: list[str] = []
        parola_ids: list[str] = []
        parola_to_label: list[str] = []
        from mail_manager.ai.heuristic import HeuristicEmailClassifier

        personal_label_lower = self.settings.PERSONAL_LABEL_NAME.lower()

        for msg in messages:
            slug = self._match_approved_category_slug(msg)
            if slug is None:
                heur = self._heuristic_cluster_proposal(msg)
                if heur is not None and self.registry.is_approved(heur.category_slug):
                    slug = heur.category_slug
            cls_res = HeuristicEmailClassifier.classify(msg)
            existing_labels_lower = {lbl.lower() for lbl in (msg.label_ids or [])}

            # Check if this email must be kept in INBOX
            if self._is_kept_in_inbox(msg, cls_res.primary_category, slug):
                if slug == "parola_del_giorno" or "unaparolaalgiorno" in (msg.sender or "").lower() or "una parola al giorno" in (msg.sender or "").lower():
                    parola_ids.append(msg.id)
                    if "una parola al giorno" not in existing_labels_lower:
                        parola_to_label.append(msg.id)
                else:
                    personal_ids.append(msg.id)
                    if personal_label_lower not in existing_labels_lower:
                        personal_to_label.append(msg.id)
                continue

            # All other emails go into buckets to be archived and marked as read
            if slug and self.registry.is_approved(slug):
                app_cat = self.registry.get_category(slug)
                target_label = app_cat.label_name if app_cat else "Notifiche & Servizi"
            elif cls_res.primary_category == PrimaryCategory.PROMOTIONS_DISCOUNTS:
                target_label = "Promozioni & Sconti"
            elif cls_res.primary_category == PrimaryCategory.TRANSACTIONAL_NOTIFICATIONS:
                target_label = "Notifiche & Servizi"
            else:
                target_label = "Altre Email"

            buckets.setdefault(target_label, []).append(msg.id)

        # Apply labels to kept emails in INBOX (without removing from Inbox)
        if parola_to_label:
            for pid in parola_to_label:
                self.gmail.apply_personal_label(pid, label_name="Una Parola al Giorno")
            logger.info("Inbox sweep: etichettate %d/%d email 'Una Parola al Giorno' in INBOX", len(parola_to_label), len(parola_ids))

        if personal_to_label:
            if hasattr(self.gmail, "service") and hasattr(self.gmail.service, "users"):
                personal_label_id = self.gmail.get_or_create_label(self.settings.PERSONAL_LABEL_NAME)
                if not self.dry_run:
                    for chunk in [personal_to_label[i : i + 1000] for i in range(0, len(personal_to_label), 1000)]:
                        body = {"ids": chunk, "addLabelIds": [personal_label_id]}
                        req = self.gmail.service.users().messages().batchModify(userId=self.gmail.user_id, body=body)
                        self.gmail._execute(req)
            else:
                for pid in personal_to_label:
                    self.gmail.apply_personal_label(pid, label_name=self.settings.PERSONAL_LABEL_NAME)
            logger.info("Inbox sweep: etichettate %d/%d email personali in INBOX", len(personal_to_label), len(personal_ids))

        stats: dict[str, int] = {
            "personal_kept": len(personal_ids),
            "parola_kept": len(parola_ids),
        }

        # Archive and label all other buckets out of INBOX
        for label_name, ids in buckets.items():
            if hasattr(self.gmail, "archive_and_label_batch"):
                self.gmail.archive_and_label_batch(
                    ids, label_name=label_name, remove_inbox=True, chunk_size=self.settings.BATCH_MODIFY_LIMIT
                )
            elif hasattr(self.gmail, "archive_and_label_promotions_batch"):
                self.gmail.archive_and_label_promotions_batch(
                    ids, label_name=label_name, chunk_size=self.settings.BATCH_MODIFY_LIMIT
                )
            else:
                self.gmail.mark_as_read_batch(ids, chunk_size=self.settings.BATCH_MODIFY_LIMIT)
            stats[label_name] = len(ids)
            logger.info("Inbox sweep: archiviate %d messaggi in '%s' e rimossi da INBOX.", len(ids), label_name)
            time.sleep(0.3)

        if not self.dry_run:
            state = self.state_manager.load()
            for ids in buckets.values():
                for mid in ids:
                    state.mark_message_processed(mid)
            for mid in personal_ids:
                state.mark_message_processed(mid)
            for mid in parola_ids:
                state.mark_message_processed(mid)
            self.state_manager.save(state)

        return stats

    def _send_digest(self, summary: PipelineRunSummary, digest_type: str = "standard") -> None:
        """Formats and sends the periodic Telegram digest report + Promotions & Discounts Report."""
        state = self.state_manager.load()
        if self.dry_run:
            from mail_manager.core.state import DigestWindowStats
            import time

            now = time.time()
            stats = DigestWindowStats(
                promotions_neutralized=summary.promotions_neutralized,
                personal_messages=summary.personal_detected,
                transactional_messages=summary.transactional_detected,
                other_messages=summary.other_detected,
                window_start_timestamp=now - 86400 * self.settings.BOOTSTRAP_DAYS,
                window_end_timestamp=now,
            )
        else:
            stats = state.reset_digest_window()
            if stats.promotions_neutralized == 0 and summary.promotions_neutralized > 0:
                stats.promotions_neutralized = summary.promotions_neutralized
            if stats.personal_messages == 0 and summary.personal_detected > 0:
                stats.personal_messages = summary.personal_detected
            if stats.transactional_messages == 0 and summary.transactional_detected > 0:
                stats.transactional_messages = summary.transactional_detected
            self.state_manager.save(state)

        unique_proposals: dict[str, EmergingPatternProposal] = {}
        for p in summary.proposals:
            unique_proposals[p.category_slug] = p

        if self.dry_run:
            disc_items = summary.promo_discount_items
            news_items = summary.promo_newsletter_items
            auto_items = summary.auto_read_items
        else:
            logged = self.daily_log.peek()
            disc_items = logged["promo_discount_items"]
            news_items = logged["promo_newsletter_items"]
            auto_items = logged["auto_read_items"]

        if digest_type == "weekly":
            sent_weekly = self.send_weekly_promotions_summary()
            summary.digest_sent = sent_weekly
            return

        sent = self.notifier.send_digest_report(
            stats=stats,
            personal_summaries=summary.personal_items,
            transactional_summaries=summary.transactional_items,
            proposals=list(unique_proposals.values()),
            digest_type=digest_type,
            discount_items=disc_items,
            auto_read_items=auto_items,
        )

        if digest_type in ("standard", "evening") and not self.dry_run:
            self.daily_log.clear()

        summary.digest_sent = sent

    def record_weekly_promotions(self, items: list[dict[str, Any]]) -> None:
        """Stores promotions in a 7-day rolling log for the weekly recap."""
        if not items:
            return
        import json
        from mail_manager.core.security import secure_read_text, secure_write_text

        now = time.time()
        existing: list[dict[str, Any]] = []
        if self.weekly_promotions_path.exists():
            try:
                data = json.loads(secure_read_text(self.weekly_promotions_path))
                if isinstance(data, list):
                    # Retain only items within last 8 days
                    existing = [it for it in data if now - it.get("timestamp", 0) <= 8 * 86400]
            except Exception as err:
                logger.warning("Error reading weekly promotions log: %s", err)

        for it in items:
            item_copy = dict(it)
            item_copy.setdefault("timestamp", now)
            if "date" in item_copy:
                item_copy["date"] = str(item_copy["date"])
            existing.append(item_copy)

        try:
            secure_write_text(
                self.weekly_promotions_path,
                json.dumps(existing, ensure_ascii=False, indent=2),
            )
        except Exception as err:
            logger.warning("Error saving weekly promotions log: %s", err)

    def send_weekly_promotions_summary(self) -> bool:
        """Collects the top 3-4 commercial offers from the past 7 days and sends the compact weekly recap."""
        import json
        from mail_manager.core.security import secure_read_text
        from mail_manager.telegram.formatter import _extract_sender_display

        now = time.time()
        items: list[dict[str, Any]] = []
        if self.weekly_promotions_path.exists():
            try:
                data = json.loads(secure_read_text(self.weekly_promotions_path))
                if isinstance(data, list):
                    items = [it for it in data if now - it.get("timestamp", 0) <= 7 * 86400]
            except Exception as err:
                logger.warning("Error reading weekly promotions: %s", err)

        seen_brands: set[str] = set()
        selected: list[dict[str, Any]] = []

        # Sort items: discount badge first, then newest
        sorted_items = sorted(
            items,
            key=lambda x: (1 if x.get("badge") else 0, x.get("timestamp", 0)),
            reverse=True,
        )

        for it in sorted_items:
            sender = it.get("sender") or ""
            brand = it.get("brand") or _extract_sender_display(sender) or "Commerciale"
            if brand.lower() in seen_brands:
                continue
            seen_brands.add(brand.lower())
            selected.append(
                {
                    "brand": brand,
                    "offer": it.get("summary") or it.get("subject") or "Offerta settimanale",
                    "badge": it.get("badge") or "",
                }
            )
            if len(selected) >= 4:
                break

        return self.notifier.send_weekly_promotions_summary(selected)


