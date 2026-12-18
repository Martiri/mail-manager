"""Unit tests for ImapGmailClient and IMAP integration."""

from __future__ import annotations

import email
from email.message import EmailMessage as PyEmailMessage
from unittest.mock import MagicMock, patch
import pytest

from mail_manager.gmail.imap_client import (
    ImapGmailClient,
    ImapAuthenticationError,
    decode_mime_header,
)
from mail_manager.core.config import Settings
from mail_manager.pipeline import MailPipeline


def test_decode_mime_header():
    assert decode_mime_header(None) == ""
    assert decode_mime_header("Simple text") == "Simple text"
    # Encoded ISO-8859-1 or UTF-8
    encoded = "=?utf-8?b?Q2lhbyBNb25kbw==?="  # Ciao Mondo
    assert decode_mime_header(encoded) == "Ciao Mondo"


def test_imap_client_init():
    client = ImapGmailClient(
        user_email="test@example.com",
        app_password="abcd efgh ijkl mnop",
        dry_run=True,
    )
    assert client.user_email == "test@example.com"
    assert client.app_password == "abcdefghijklmnop"  # stripped spaces
    assert client.dry_run is True


def test_imap_authenticate_missing_password():
    client = ImapGmailClient(user_email="test@example.com", app_password="")
    with pytest.raises(ImapAuthenticationError, match="GMAIL_APP_PASSWORD non configurata"):
        client.authenticate()


@patch("imaplib.IMAP4_SSL")
def test_imap_authenticate_success(mock_imap_cls):
    mock_instance = MagicMock()
    mock_instance.login.return_value = ("OK", [b"Success"])
    mock_instance.list.return_value = ("OK", [b'(\\All) "/" "[Gmail]/All Mail"'])
    mock_imap_cls.return_value = mock_instance

    client = ImapGmailClient(
        user_email="francesco05.martiri@gmail.com",
        app_password="secretpassword12",
    )
    assert client.authenticate() is True
    mock_instance.login.assert_called_once_with("francesco05.martiri@gmail.com", "secretpassword12")
    assert client._detect_all_mail_folder() == '"[Gmail]/All Mail"'


def test_imap_verify_account():
    client = ImapGmailClient(user_email="francesco05.martiri@gmail.com")
    assert client.verify_account("francesco05.martiri@gmail.com") is True

    with pytest.raises(ImapAuthenticationError, match="Account mismatch"):
        client.verify_account("other@gmail.com")


def test_parse_imap_message_text_and_html():
    client = ImapGmailClient(user_email="test@example.com")

    # Construct synthetic MIME message
    msg = PyEmailMessage()
    msg["From"] = "Mittente <mittente@example.com>"
    msg["To"] = "test@example.com"
    msg["Subject"] = "Test Oggetto Email"
    msg["Date"] = "Mon, 9 Nov 2026 12:00:00 +0100"
    msg.set_content("Corpo del messaggio di prova in testo semplice.")

    raw_bytes = msg.as_bytes()
    parsed = client._parse_imap_message(raw_bytes, uid="12345", labels=["INBOX"])

    assert parsed is not None
    assert parsed.id == "12345"
    assert "mittente@example.com" in parsed.sender
    assert parsed.subject == "Test Oggetto Email"
    assert "Corpo del messaggio di prova" in parsed.body_text
    assert parsed.label_ids == ["INBOX"]


@patch("imaplib.IMAP4_SSL")
def test_mark_as_read_and_archive_dry_run(mock_imap_cls):
    mock_instance = MagicMock()
    mock_imap_cls.return_value = mock_instance

    client = ImapGmailClient(
        user_email="test@example.com",
        app_password="pwd",
        dry_run=True,
    )
    # Dry run should not call IMAP STORE
    client.mark_as_read_batch(["123", "456"])
    client.archive_and_label_batch(["123"], label_name="TestLabel")
    mock_instance.uid.assert_not_called()


@patch("imaplib.IMAP4_SSL")
def test_pipeline_selects_imap_client(mock_imap_cls, tmp_path):
    settings = Settings(
        GMAIL_USER="francesco05.martiri@gmail.com",
        GMAIL_APP_PASSWORD="test-app-password",
        TELEGRAM_BOT_TOKEN="123456:FAKE_TOKEN",
        TELEGRAM_CHAT_ID=12345678,
        PROJECT_ROOT=tmp_path,
        STATE_FILE=tmp_path / "data" / "state.json",
        TOKEN_FILE=tmp_path / "token.json",
        CREDENTIALS_FILE=tmp_path / "credentials.json",
    )
    assert settings.is_imap_mode is True

    pipeline = MailPipeline(settings=settings)
    assert isinstance(pipeline.gmail, ImapGmailClient)
    assert pipeline.gmail.app_password == "test-app-password"


def test_modified_utf7_encode_decode():
    from mail_manager.gmail.imap_client import encode_modified_utf7, decode_modified_utf7

    cases = [
        "Università & ER.GO",
        "Promozioni & Sconti",
        "Salute & PA (FSE/CIE)",
        "Una Parola al Giorno",
        "Semplice",
    ]
    for c in cases:
        enc = encode_modified_utf7(c)
        assert all(ord(char) < 128 for char in enc), f"Non-ASCII in {enc}"
        dec = decode_modified_utf7(enc)
        assert dec == c


@patch("imaplib.IMAP4_SSL")
def test_archive_and_label_batch_live(mock_imap_cls):
    mock_instance = MagicMock()
    mock_instance.noop.return_value = ("OK", [b"OK"])
    mock_instance.login.return_value = ("OK", [b"Success"])
    mock_instance.uid.return_value = ("OK", [b"12345"])
    mock_instance.select.return_value = ("OK", [b"100"])
    mock_imap_cls.return_value = mock_instance

    client = ImapGmailClient(
        user_email="test@example.com",
        app_password="secretpassword12",
        dry_run=False,
    )
    client._imap = mock_instance
    client._all_mail_folder = '"[Gmail]/All Mail"'

    # Archive email with accented label
    client.archive_and_label_batch(
        message_ids=["1a1c0090c65a1bd6"],
        label_name="Università & ER.GO",
        remove_inbox=True,
    )

    # Verify UID store calls: 1. \Seen, 2. +X-GM-LABELS with UTF-7, 3. -X-GM-LABELS (\Inbox)
    calls = mock_instance.uid.call_args_list
    assert len(calls) >= 3

    # Check that \Inbox is removed without double quotes or escaped backslashes
    inbox_call = [c for c in calls if len(c.args) >= 4 and "-X-GM-LABELS" == c.args[2]]
    assert len(inbox_call) == 1
    assert inbox_call[0].args[3] == r"(\Inbox)"

    # Check that label is added with modified UTF-7 (ASCII only)
    label_call = [c for c in calls if len(c.args) >= 4 and "+X-GM-LABELS" == c.args[2]]
    assert len(label_call) == 1
    assert label_call[0].args[3] == '("Universit&AOA- &- ER.GO")'


def test_is_kept_in_inbox_rule():
    from mail_manager.ai.models import PrimaryCategory
    from mail_manager.gmail.models import EmailMessage
    from datetime import datetime, timezone

    dt = datetime.now(timezone.utc)

    # 1. Personal message -> KEPT
    msg_personal = EmailMessage(
        id="1", thread_id="1", sender="mario.rossi@gmail.com", recipient="me@gmail.com",
        subject="Ciao Francesco", snippet="Come stai?", body_text="Come stai?", date=dt
    )
    assert MailPipeline._is_kept_in_inbox(msg_personal, PrimaryCategory.PERSONAL_CONVERSATIONS) is True

    # 2. Una parola al giorno -> KEPT
    msg_upag = EmailMessage(
        id="2", thread_id="2", sender="\"Una parola al giorno.it\" <upag@unaparolaalgiorno.it>",
        recipient="me@gmail.com", subject="Il tempo, lo spazio, le storie", snippet="", body_text="", date=dt
    )
    assert MailPipeline._is_kept_in_inbox(msg_upag, PrimaryCategory.OTHER, matched_slug="parola_del_giorno") is True

    # 3. Promotion -> NOT KEPT
    msg_promo = EmailMessage(
        id="3", thread_id="3", sender="sconti@negozio.it", recipient="me@gmail.com",
        subject="Sconto 50%", snippet="", body_text="", date=dt
    )
    assert MailPipeline._is_kept_in_inbox(msg_promo, PrimaryCategory.PROMOTIONS_DISCOUNTS) is False

    # 4. Transactional -> NOT KEPT
    msg_tx = EmailMessage(
        id="4", thread_id="4", sender="noreply@banca.it", recipient="me@gmail.com",
        subject="Estratto conto", snippet="", body_text="", date=dt
    )
    assert MailPipeline._is_kept_in_inbox(msg_tx, PrimaryCategory.TRANSACTIONAL_NOTIFICATIONS) is False


@patch("imaplib.IMAP4_SSL")
def test_imap_create_label_if_missing_and_discovery_approval(mock_imap_cls, tmp_path):
    """Regression test: ImapGmailClient supports create_label_if_missing and CategoryDiscoveryTracker."""
    import imaplib
    from datetime import datetime, timezone
    from mail_manager.ai.discovery import CategoryDiscoveryTracker
    from mail_manager.ai.models import EmergingPatternProposal
    from mail_manager.gmail.models import EmailMessage

    mock_instance = MagicMock()
    mock_instance.noop.return_value = ("OK", [b"OK"])
    mock_instance.create.return_value = ("OK", [b"Success"])
    mock_imap_cls.return_value = mock_instance

    client = ImapGmailClient(
        user_email="test@example.com",
        app_password="secretpassword12",
        dry_run=False,
    )
    client._imap = mock_instance

    # 1. Alias create_label_if_missing works, sanitizes quotes, and caches
    lbl = client.create_label_if_missing('  "Wwf Italia"  ')
    assert lbl == "Wwf Italia"
    mock_instance.create.assert_called_once_with('"Wwf Italia"')
    assert client.create_label_if_missing("Wwf Italia") == "Wwf Italia"
    assert mock_instance.create.call_count == 1  # cached

    # 2. ALREADYEXISTS IMAP4.error is handled gracefully
    mock_instance.create.side_effect = imaplib.IMAP4.error(b"[ALREADYEXISTS] Duplicate folder name")
    assert client.create_label_if_missing("Esistente") == "Esistente"

    # 3. End-to-end CategoryDiscoveryTracker.approve_category with ImapGmailClient
    mock_instance.create.side_effect = None
    mock_instance.create.return_value = ("OK", [b"Success"])
    tracker = CategoryDiscoveryTracker(
        state_file=tmp_path / "emerging.json",
        recurrence_threshold=2,
    )
    dt = datetime.now(timezone.utc)
    for i in range(2):
        msg = EmailMessage(
            id=f"m{i}",
            thread_id=f"t{i}",
            sender="WWF Italia <newsletter@email.wwf.it>",
            recipient="test@example.com",
            subject=f"WWF #{i}",
            snippet="",
            body_text="",
            date=dt,
        )
        tracker.process_proposal(
            msg,
            EmergingPatternProposal(
                category_slug="wwf",
                proposed_label_name="Wwf Italia",
                description="Email ricorrenti da email.wwf.it",
            ),
            now=dt,
        )

    ok, feedback = tracker.approve_category("wwf", gmail_client=client, retroactive_labeling=False)
    assert ok is True
    assert "Wwf Italia" in feedback
    assert tracker.registry.is_approved("wwf")


def test_imap_create_label_dry_run():
    client = ImapGmailClient(user_email="test@example.com", app_password="pwd", dry_run=True)
    assert client.create_label_if_missing("Nuova Categoria") == "Nuova Categoria"
