"""End-to-End Pipeline & CLI Tests."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock

from mail_manager.ai.models import (
    EmailClassificationResult,
    EmergingPatternProposal,
    PrimaryCategory,
)
from mail_manager.cli import build_parser
from mail_manager.core.state import StateManager
from mail_manager.gmail.models import EmailMessage
from mail_manager.pipeline import MailPipeline


def _make_email(msg_id: str, sender: str, subject: str, unread: bool = True) -> EmailMessage:
    return EmailMessage(
        id=msg_id,
        thread_id=f"th_{msg_id}",
        history_id="1001",
        sender=sender,
        recipient="francesco05.martiri@gmail.com",
        subject=subject,
        snippet=subject,
        body_text=subject,
        date=datetime.now(timezone.utc),
        label_ids=["INBOX", "UNREAD"] if unread else ["INBOX"],
        headers={"From": sender, "Subject": subject},
    )


def test_pipeline_bootstrap_e2e_flow(tmp_path):
    """Tests full E2E pipeline: promo marked read, personal labeled, digest sent."""
    state_mgr = StateManager(state_file=tmp_path / "state.json")

    mock_gmail = MagicMock()
    mock_gmail.service = MagicMock()
    mock_gmail.fetch_bootstrap_messages.return_value = [
        _make_email("msg_promo", "Offerte <promo@zalando.it>", "Sconto 50%"),
        _make_email("msg_pers", "Mario Rossi <mario.rossi@gmail.com>", "Cena stasera?"),
        _make_email("msg_tx", "Amazon <order-update@amazon.it>", "Il tuo ordine è stato spedito"),
    ]
    mock_gmail.get_profile.return_value = {"historyId": "9999"}

    mock_classifier = MagicMock()
    mock_classifier.classify_batch.return_value = [
        EmailClassificationResult(
            message_id="msg_promo",
            primary_category=PrimaryCategory.PROMOTIONS_DISCOUNTS,
            confidence=0.98,
            summary="Sconto del 50% su Zalando.",
        ),
        EmailClassificationResult(
            message_id="msg_pers",
            primary_category=PrimaryCategory.PERSONAL_CONVERSATIONS,
            confidence=0.95,
            summary="Mario Rossi chiede di uscire a cena stasera.",
            is_personal_urgent=True,
        ),
        EmailClassificationResult(
            message_id="msg_tx",
            primary_category=PrimaryCategory.TRANSACTIONAL_NOTIFICATIONS,
            confidence=0.96,
            summary="Amazon conferma la spedizione dell'ordine.",
            emerging_proposal=EmergingPatternProposal(
                category_slug="ordini_ecommerce",
                proposed_label_name="Ordini e Spedizioni",
                description="Conferme d'ordine e tracking spedizioni",
                confidence=0.88,
            ),
        ),
    ]

    mock_notifier = MagicMock()
    mock_notifier.send_digest_report.return_value = True
    mock_notifier.send_immediate_alert.return_value = True
    mock_notifier.send_category_proposal.return_value = True

    pipeline = MailPipeline(
        gmail_client=mock_gmail,
        classifier=mock_classifier,
        state_manager=state_mgr,
        notifier=mock_notifier,
        dry_run=False,
    )

    summary = pipeline.run_cycle(bootstrap=True, send_digest=True)

    assert summary.fetched_count == 3
    assert summary.processed_count == 3
    assert summary.promotions_neutralized == 1
    assert summary.personal_detected == 1
    assert summary.transactional_detected == 1
    assert summary.digest_sent is True

    mock_gmail.archive_and_label_batch.assert_any_call(
        ["msg_promo"], label_name="Promozioni & Sconti", chunk_size=1000
    )
    mock_gmail.archive_and_label_batch.assert_any_call(
        ["msg_tx"], label_name="Notifiche & Servizi", chunk_size=1000
    )
    mock_gmail.apply_personal_label.assert_called_once_with(
        "msg_pers", label_name="Conversazioni Personali"
    )


def test_cli_parser_flags():
    """Verifies CLI parser accepts all required flags."""
    parser = build_parser()
    args = parser.parse_args(["--bootstrap", "--dry-run", "--send-digest", "--max-messages", "25"])
    assert args.bootstrap is True
    assert args.dry_run is True
    assert args.send_digest is True
    assert args.max_messages == 25


def test_sweep_inbox_routes_dynamic_approved_category_and_skips_labeled_kept(tmp_path):
    """sweep_inbox routes dynamically approved categories and avoids re-labeling already labeled INBOX emails."""
    state_mgr = StateManager(state_file=tmp_path / "state.json")
    mock_gmail = MagicMock()
    mock_gmail.service = MagicMock()
    mock_gmail.user_id = "me"
    mock_gmail.fetch_inbox_messages.return_value = [
        _make_email("msg_wwf", "WWF Italia <newsletter@email.wwf.it>", "Campagna Panda"),
        EmailMessage(
            id="msg_upag_labeled",
            thread_id="th_upag",
            sender="Una parola al giorno <upag@unaparolaalgiorno.it>",
            recipient="francesco05.martiri@gmail.com",
            subject="Parola di oggi",
            snippet="",
            body_text="",
            date=datetime.now(timezone.utc),
            label_ids=["INBOX", "UNREAD", "Una Parola al Giorno"],
            headers={},
        ),
    ]

    pipeline = MailPipeline(
        gmail_client=mock_gmail,
        state_manager=state_mgr,
        notifier=MagicMock(),
        dry_run=False,
    )
    pipeline.registry.register_approval(
        category_slug="wwf",
        label_name="Wwf Italia",
        description="Email ricorrenti da email.wwf.it",
    )

    stats = pipeline.sweep_inbox(days=30, max_messages=50)

    assert stats["Wwf Italia"] == 1
    assert stats["parola_kept"] == 1
    mock_gmail.archive_and_label_batch.assert_called_once_with(
        ["msg_wwf"], label_name="Wwf Italia", remove_inbox=True, chunk_size=1000
    )
    mock_gmail.apply_personal_label.assert_not_called()
