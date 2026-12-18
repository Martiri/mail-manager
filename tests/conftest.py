"""Pytest fixtures and mock engine for Milestone 1."""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from typing import Any, Callable, Optional
from unittest.mock import patch

from googleapiclient.errors import HttpError
from httplib2 import Response
import pytest


class MockHttpRequest:
    """Emulates a googleapiclient.http.HttpRequest object."""

    def __init__(
        self,
        return_value: Any = None,
        side_effect: Optional[Exception | Callable] = None,
    ) -> None:
        self._return_value = return_value
        self._side_effect = side_effect

    def execute(self) -> Any:
        if self._side_effect:
            if isinstance(self._side_effect, Exception):
                raise self._side_effect
            elif callable(self._side_effect):
                return self._side_effect()
        return self._return_value


class MockMessagesResource:
    def __init__(self, service: MockGmailService) -> None:
        self.service = service

    def list(self, userId: str = "me", q: Optional[str] = None, pageToken: Optional[str] = None, maxResults: int = 100, includeSpamTrash: bool = False) -> MockHttpRequest:
        return self.service.messages_list(userId=userId, q=q, pageToken=pageToken, maxResults=maxResults, includeSpamTrash=includeSpamTrash)

    def list_next(self, previous_request: Any, previous_response: dict[str, Any]) -> Optional[MockHttpRequest]:
        next_token = previous_response.get("nextPageToken")
        if not next_token:
            return None
        return self.list(userId="me", pageToken=next_token)

    def get(self, userId: str = "me", id: Optional[str] = None, format: str = "full", metadataHeaders: Optional[list[str]] = None) -> MockHttpRequest:
        return self.service.messages_get(userId=userId, id=id, format=format, metadataHeaders=metadataHeaders)

    def modify(self, userId: str = "me", id: Optional[str] = None, body: Optional[dict[str, Any]] = None) -> MockHttpRequest:
        return self.service.messages_modify(userId=userId, id=id, body=body)

    def batchModify(self, userId: str = "me", body: Optional[dict[str, Any]] = None) -> MockHttpRequest:
        return self.service.messages_batchModify(userId=userId, body=body)


class MockLabelsResource:
    def __init__(self, service: MockGmailService) -> None:
        self.service = service

    def list(self, userId: str = "me") -> MockHttpRequest:
        return self.service.labels_list(userId=userId)

    def list_labels(self, userId: str = "me") -> MockHttpRequest:
        return self.service.labels_list(userId=userId)

    def create(self, userId: str = "me", body: Optional[dict[str, Any]] = None) -> MockHttpRequest:
        return self.service.labels_create(userId=userId, body=body)


class MockHistoryResource:
    def __init__(self, service: MockGmailService) -> None:
        self.service = service

    def list(self, userId: str = "me", startHistoryId: Optional[str] = None, historyTypes: Optional[list[str]] = None, pageToken: Optional[str] = None, maxResults: int = 100) -> MockHttpRequest:
        return self.service.history_list(userId=userId, startHistoryId=startHistoryId, historyTypes=historyTypes, pageToken=pageToken, maxResults=maxResults)

    def list_history(self, userId: str = "me", startHistoryId: Optional[str] = None, historyTypes: Optional[list[str]] = None, pageToken: Optional[str] = None, maxResults: int = 100) -> MockHttpRequest:
        return self.service.history_list(userId=userId, startHistoryId=startHistoryId, historyTypes=historyTypes, pageToken=pageToken, maxResults=maxResults)


class MockUsersResource:
    def __init__(self, service: MockGmailService) -> None:
        self.service = service

    def messages(self) -> MockMessagesResource:
        return self.service._messages_res

    def labels(self) -> MockLabelsResource:
        return self.service._labels_res

    def history(self) -> MockHistoryResource:
        return self.service._history_res

    def getProfile(self, userId: str = "me") -> MockHttpRequest:
        return self.service.getProfile(userId=userId)


class MockGmailService:
    """Comprehensive in-memory mock of the Gmail API v1 Resource.

    Tracks state and allows programming error conditions.
    """

    def __init__(self, user_email: str = "francesco05.martiri@gmail.com") -> None:
        self.user_email = user_email
        self.messages: dict[str, dict[str, Any]] = {}
        self.labels: dict[str, dict[str, Any]] = {
            "INBOX": {"id": "INBOX", "name": "INBOX", "type": "system"},
            "UNREAD": {"id": "UNREAD", "name": "UNREAD", "type": "system"},
            "CATEGORY_PROMOTIONS": {"id": "CATEGORY_PROMOTIONS", "name": "CATEGORY_PROMOTIONS", "type": "system"},
            "CATEGORY_PERSONAL": {"id": "CATEGORY_PERSONAL", "name": "CATEGORY_PERSONAL", "type": "system"},
        }
        self.history_records: list[dict[str, Any]] = []
        self.current_history_id: str = "100000"

        # Call recorders for assertion
        self.batch_modify_calls: list[dict[str, Any]] = []
        self.modify_calls: list[dict[str, Any]] = []
        self.created_labels: list[dict[str, Any]] = []

        # Programmable failure triggers
        self.fail_history_list: Optional[Exception] = None
        self.fail_labels_create: Optional[Exception] = None
        self.deleted_message_ids: set[str] = set()
        self.rate_limit_counter: int = 0

        self._messages_res = MockMessagesResource(self)
        self._labels_res = MockLabelsResource(self)
        self._history_res = MockHistoryResource(self)
        self._users_res = MockUsersResource(self)

    def users(self) -> MockUsersResource:
        return self._users_res

    # Profile
    def getProfile(self, userId: str = "me") -> MockHttpRequest:
        def _exec():
            return {
                "emailAddress": self.user_email,
                "messagesTotal": len(self.messages),
                "threadsTotal": len(self.messages),
                "historyId": self.current_history_id,
            }
        return MockHttpRequest(side_effect=_exec)

    # Messages implementation
    def messages_list(self, userId: str = "me", q: Optional[str] = None, pageToken: Optional[str] = None, maxResults: int = 100, includeSpamTrash: bool = False) -> MockHttpRequest:
        def _exec():
            all_ids = list(self.messages.keys())
            page_size = maxResults
            start_idx = int(pageToken) if pageToken and pageToken.isdigit() else 0
            end_idx = start_idx + page_size
            page_ids = all_ids[start_idx:end_idx]

            resp: dict[str, Any] = {
                "messages": [{"id": mid, "threadId": mid} for mid in page_ids],
                "resultSizeEstimate": len(all_ids),
            }
            if end_idx < len(all_ids):
                resp["nextPageToken"] = str(end_idx)
            return resp

        return MockHttpRequest(side_effect=_exec)

    def messages_get(self, userId: str = "me", id: Optional[str] = None, format: str = "full", metadataHeaders: Optional[list[str]] = None) -> MockHttpRequest:
        def _exec():
            if id in self.deleted_message_ids or id not in self.messages:
                resp = Response({"status": 404, "reason": "Not Found"})
                raise HttpError(resp, b'{"error": {"code": 404, "message": "Message not found"}}')
            return self.messages[id]

        return MockHttpRequest(side_effect=_exec)

    def messages_modify(self, userId: str = "me", id: Optional[str] = None, body: Optional[dict[str, Any]] = None) -> MockHttpRequest:
        def _exec():
            self.modify_calls.append({"id": id, "body": body or {}})
            if id not in self.messages:
                resp = Response({"status": 404, "reason": "Not Found"})
                raise HttpError(resp, b'{"error": {"code": 404, "message": "Message not found"}}')

            msg = self.messages[id]
            labels = set(msg.get("labelIds", []))
            for add_lbl in (body or {}).get("addLabelIds", []):
                labels.add(add_lbl)
            for rem_lbl in (body or {}).get("removeLabelIds", []):
                labels.discard(rem_lbl)
            msg["labelIds"] = list(labels)
            return msg

        return MockHttpRequest(side_effect=_exec)

    def messages_batchModify(self, userId: str = "me", body: Optional[dict[str, Any]] = None) -> MockHttpRequest:
        def _exec():
            if self.rate_limit_counter > 0:
                self.rate_limit_counter -= 1
                resp = Response({"status": 429, "reason": "Too Many Requests"})
                raise HttpError(resp, b'{"error": {"code": 429, "message": "User Rate Limit Exceeded"}}')

            ids = (body or {}).get("ids", [])
            if len(ids) > 1000:
                resp = Response({"status": 400, "reason": "Bad Request"})
                raise HttpError(resp, b'{"error": {"code": 400, "message": "Max 1000 items per batch"}}')

            self.batch_modify_calls.append(body or {})
            remove_labels = set((body or {}).get("removeLabelIds", []))
            add_labels = set((body or {}).get("addLabelIds", []))

            for mid in ids:
                if mid in self.messages:
                    curr = set(self.messages[mid].get("labelIds", []))
                    curr.difference_update(remove_labels)
                    curr.update(add_labels)
                    self.messages[mid]["labelIds"] = list(curr)
            return {}

        return MockHttpRequest(side_effect=_exec)

    # Labels implementation
    def labels_list(self, userId: str = "me") -> MockHttpRequest:
        def _exec():
            return {"labels": list(self.labels.values())}
        return MockHttpRequest(side_effect=_exec)

    def labels_create(self, userId: str = "me", body: Optional[dict[str, Any]] = None) -> MockHttpRequest:
        def _exec():
            if self.fail_labels_create:
                raise self.fail_labels_create

            name = (body or {}).get("name")
            for lbl in self.labels.values():
                if lbl["name"] == name:
                    resp = Response({"status": 409, "reason": "Conflict"})
                    raise HttpError(resp, b'{"error": {"code": 409, "message": "Label exists"}}')

            new_id = f"Label_{len(self.labels) + 100}"
            label_obj = {
                "id": new_id,
                "name": name,
                "type": "user",
                "labelListVisibility": (body or {}).get("labelListVisibility", "labelShow"),
                "messageListVisibility": (body or {}).get("messageListVisibility", "show"),
            }
            self.labels[new_id] = label_obj
            self.created_labels.append(label_obj)
            return label_obj

        return MockHttpRequest(side_effect=_exec)

    # History implementation
    def history_list(self, userId: str = "me", startHistoryId: Optional[str] = None, historyTypes: Optional[list[str]] = None, pageToken: Optional[str] = None, maxResults: int = 100) -> MockHttpRequest:
        def _exec():
            if self.fail_history_list:
                raise self.fail_history_list

            return {
                "history": self.history_records,
                "historyId": self.current_history_id,
            }
        return MockHttpRequest(side_effect=_exec)


def encode_body(text: str) -> str:
    """Encode body string as base64url without trailing padding."""
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")


def build_gmail_api_message(
    msg_id: str,
    sender: str,
    recipient: str,
    subject: str,
    body_text: str,
    html_text: Optional[str] = None,
    headers: Optional[dict[str, str]] = None,
    label_ids: Optional[list[str]] = None,
    internal_date: Optional[str] = None,
    snippet: Optional[str] = None,
) -> dict[str, Any]:
    """Constructs a complete Gmail API Message resource dictionary."""
    if headers is None:
        headers = {}
    if label_ids is None:
        label_ids = ["INBOX", "UNREAD"]
    if internal_date is None:
        internal_date = str(int(datetime.now(timezone.utc).timestamp() * 1000))
    if snippet is None:
        snippet = body_text[:100]

    header_list = [
        {"name": "From", "value": sender},
        {"name": "To", "value": recipient},
        {"name": "Subject", "value": subject},
        {"name": "Date", "value": "Sat, 31 Oct 2026 14:00:00 +0100"},
    ]
    for k, v in headers.items():
        header_list.append({"name": k, "value": v})

    parts = [
        {
            "partId": "0",
            "mimeType": "text/plain",
            "body": {
                "size": len(body_text.encode("utf-8")),
                "data": encode_body(body_text),
            },
        }
    ]
    if html_text:
        parts.append(
            {
                "partId": "1",
                "mimeType": "text/html",
                "body": {
                    "size": len(html_text.encode("utf-8")),
                    "data": encode_body(html_text),
                },
            }
        )

    return {
        "id": msg_id,
        "threadId": f"thread_{msg_id}",
        "labelIds": label_ids,
        "snippet": snippet,
        "historyId": "1001",
        "internalDate": internal_date,
        "payload": {
            "partId": "",
            "mimeType": "multipart/alternative" if html_text else "text/plain",
            "headers": header_list,
            "body": {"size": 0},
            "parts": parts,
        },
    }


def make_promotional_email(
    msg_id: str = "promo_101",
    brand: str = "Zalando Privé",
    discount: str = "70%",
    label_ids: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Creates a high-fidelity synthetic promotional marketing email."""
    if label_ids is None:
        label_ids = ["INBOX", "UNREAD", "CATEGORY_PROMOTIONS"]
    sender = f'"{brand}" <newsletter@marketing.zalando.it>'
    subject = f"Solo per te: sconti fino al {discount} su tutta la collezione!"
    body = (
        f"Gentile cliente,\n\napprofitta degli sconti imperdibili fino al {discount} "
        f"su abbigliamento e calzature. L'offerta scade a mezzanotte!\n\n"
        f"Clicca qui per visualizzare i saldi esclusivi: https://zalando.it/promo\n"
    )
    headers = {
        "List-Unsubscribe": "<https://zalando.it/unsub?id=99281>, <mailto:unsub@zalando.it>",
        "Precedence": "bulk",
        "X-Mailer": "MarketingEngine-v4",
    }
    return build_gmail_api_message(
        msg_id=msg_id,
        sender=sender,
        recipient="francesco05.martiri@gmail.com",
        subject=subject,
        body_text=body,
        headers=headers,
        label_ids=label_ids,
    )


def make_personal_email(
    msg_id: str = "pers_201",
    sender_name: str = "Mario Rossi",
    sender_email: str = "mario.rossi@gmail.com",
    label_ids: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Creates a realistic synthetic personal communication email."""
    if label_ids is None:
        label_ids = ["INBOX", "UNREAD", "CATEGORY_PERSONAL"]
    sender = f'"{sender_name}" <{sender_email}>'
    subject = "Ci vediamo sabato per il giro sui Colli Euganei?"
    body = (
        f"Ciao Francesco,\n\ncome stai? Volevo sapere se questo sabato mattina sei libero "
        f"per fare quell'escursione in mountain bike di cui parlavamo la scorsa settimana.\n"
        f"Fammi sapere così mi organizzo per caricare le bici in macchina!\n\nUn abbraccio,\nMario"
    )
    return build_gmail_api_message(
        msg_id=msg_id,
        sender=sender,
        recipient="francesco05.martiri@gmail.com",
        subject=subject,
        body_text=body,
        headers={},
        label_ids=label_ids,
    )


def make_transactional_email(
    msg_id: str = "trans_301",
    bank_name: str = "Intesa Sanpaolo",
    tx_amount: str = "150,00 EUR",
    label_ids: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Creates a realistic synthetic transactional bank/order notification email."""
    if label_ids is None:
        label_ids = ["INBOX", "UNREAD", "CATEGORY_UPDATES"]
    sender = f'"{bank_name}" <notifiche@bancaintesa.it>'
    subject = f"Notifica bonifico bancario eseguito - {tx_amount}"
    body = (
        f"Gentile cliente,\n\nle confermiamo che il bonifico SEPA di {tx_amount} "
        f"è stato regolarmente addebitato sul suo conto corrente.\n"
        f"Codice identificativo operazione CRO: 82749281749201.\n\n"
        f"Servizio Clienti {bank_name}"
    )
    headers = {
        "Auto-Submitted": "auto-generated",
        "X-Priority": "1",
    }
    return build_gmail_api_message(
        msg_id=msg_id,
        sender=sender,
        recipient="francesco05.martiri@gmail.com",
        subject=subject,
        body_text=body,
        headers=headers,
        label_ids=label_ids,
    )


def make_edge_case_email(case_type: str, msg_id: str = "edge_999") -> dict[str, Any]:
    """Creates specific edge case email structures for robust testing."""
    if case_type == "missing_subject":
        msg = build_gmail_api_message(
            msg_id=msg_id,
            sender="anon@test.com",
            recipient="francesco05.martiri@gmail.com",
            subject="",
            body_text="Test email without subject line.",
        )
        msg["payload"]["headers"] = [h for h in msg["payload"]["headers"] if h["name"] != "Subject"]
        return msg

    elif case_type == "html_only":
        msg = build_gmail_api_message(
            msg_id=msg_id,
            sender="html@test.com",
            recipient="francesco05.martiri@gmail.com",
            subject="HTML Only Newsletter",
            body_text="",
            html_text="<html><body><h1>Titolo</h1><p>Contenuto formattato HTML</p></body></html>",
        )
        msg["payload"]["parts"] = [p for p in msg["payload"]["parts"] if p["mimeType"] == "text/html"]
        msg["snippet"] = "Titolo Contenuto formattato HTML"
        return msg

    elif case_type == "empty_body":
        msg = build_gmail_api_message(
            msg_id=msg_id,
            sender="empty@test.com",
            recipient="francesco05.martiri@gmail.com",
            subject="Oggetto senza corpo",
            body_text="",
            snippet="Solo anteprima snippet",
        )
        msg["payload"]["parts"] = []
        return msg

    raise ValueError(f"Unknown edge case type: {case_type}")


@pytest.fixture
def temp_secrets_dir(tmp_path: Path) -> Path:
    """Creates a temporary secure directory with mode 0o700."""
    sec_dir = tmp_path / "secrets"
    sec_dir.mkdir(mode=0o700)
    return sec_dir


@pytest.fixture
def valid_credentials_file(temp_secrets_dir: Path) -> Path:
    """Writes a dummy valid credentials.json with 0o600 permissions."""
    path = temp_secrets_dir / "credentials.json"
    content = {
        "installed": {
            "client_id": "test-client-id.apps.googleusercontent.com",
            "project_id": "mail-assistant-test",
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "client_secret": "GOCSPX-dummy-client-secret-12345",
            "redirect_uris": ["http://localhost"],
        }
    }
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with open(fd, "w") as f:
        json.dump(content, f)
    return path


@pytest.fixture
def valid_token_file(temp_secrets_dir: Path) -> Path:
    """Writes an active, non-expired token.json with 0o600 permissions."""
    path = temp_secrets_dir / "token.json"
    content = {
        "token": "ya29.active_mock_token_123456",
        "refresh_token": "1//04_mock_refresh_token_7890",
        "token_uri": "https://oauth2.googleapis.com/token",
        "client_id": "test-client-id.apps.googleusercontent.com",
        "client_secret": "GOCSPX-dummy-client-secret-12345",
        "scopes": ["https://www.googleapis.com/auth/gmail.modify"],
        "expiry": "2030-01-01T00:00:00.000000Z",
    }
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with open(fd, "w") as f:
        json.dump(content, f)
    return path


@pytest.fixture
def expired_token_file(temp_secrets_dir: Path) -> Path:
    """Writes an expired token.json with valid refresh_token (0o600)."""
    path = temp_secrets_dir / "expired_token.json"
    content = {
        "token": "ya29.expired_token_abcdef",
        "refresh_token": "1//04_valid_refresh_token_xyz",
        "token_uri": "https://oauth2.googleapis.com/token",
        "client_id": "test-client-id.apps.googleusercontent.com",
        "client_secret": "GOCSPX-dummy-client-secret-12345",
        "scopes": ["https://www.googleapis.com/auth/gmail.modify"],
        "expiry": "2020-01-01T00:00:00.000000Z",
    }
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with open(fd, "w") as f:
        json.dump(content, f)
    return path


@pytest.fixture
def insecure_token_file(temp_secrets_dir: Path) -> Path:
    """Writes a token.json with insecure permissions (0o644)."""
    path = temp_secrets_dir / "insecure_token.json"
    content = {"token": "dummy", "refresh_token": "dummy"}
    path.write_text(json.dumps(content))
    os.chmod(path, 0o644)
    return path


@pytest.fixture
def mock_gmail_service() -> MockGmailService:
    """Instantiates a fresh MockGmailService with preloaded test emails."""
    service = MockGmailService()
    p1 = make_promotional_email("promo_1")
    p2 = make_promotional_email("promo_2")
    m1 = make_personal_email("pers_1")
    t1 = make_transactional_email("trans_1")

    for msg in [p1, p2, m1, t1]:
        service.messages[msg["id"]] = msg

    return service


@pytest.fixture
def mock_google_build(mock_gmail_service: MockGmailService):
    """Patches googleapiclient.discovery.build to return mock_gmail_service."""
    with patch("googleapiclient.discovery.build", return_value=mock_gmail_service) as mock_b:
        yield mock_b


# =====================================================================
# MILESTONE 2: AI & HEURISTIC FIXTURES
# =====================================================================
from mail_manager.gmail.models import EmailMessage


@pytest.fixture
def temp_data_dir(tmp_path: Path) -> Path:
    """Provides an isolated directory for state and discovery tracker tests."""
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


@pytest.fixture
def sample_email_promo() -> EmailMessage:
    """Returns a canonical EmailMessage instance for a promotional newsletter."""
    return EmailMessage(
        id="msg_promo_01",
        thread_id="th_promo_01",
        sender='"Zalando Privé" <newsletter@marketing.zalando.it>',
        recipient="francesco05.martiri@gmail.com",
        subject="Saldi straordinari: fino al -70% su calzature!",
        snippet="Approfitta subito degli sconti imperdibili su tutte le scarpe.",
        body_text="Gentile cliente, approfitta degli sconti imperdibili fino al 70%.",
        date=datetime.now(timezone.utc),
        label_ids=["INBOX", "UNREAD"],
        headers={
            "List-Unsubscribe": "<mailto:unsub@zalando.it>, <https://zalando.it/unsub>",
            "Precedence": "bulk",
            "From": '"Zalando Privé" <newsletter@marketing.zalando.it>',
            "Subject": "Saldi straordinari: fino al -70% su calzature!",
        },
    )


@pytest.fixture
def sample_email_personal() -> EmailMessage:
    """Returns a canonical EmailMessage instance for a personal conversation."""
    return EmailMessage(
        id="msg_pers_01",
        thread_id="th_pers_01",
        sender='"Mario Rossi" <mario.rossi@gmail.com>',
        recipient="francesco05.martiri@gmail.com",
        subject="Ci vediamo sabato per la pizza?",
        snippet="Ciao Francesco, come stai? Volevo sapere se sabato sera ci sei.",
        body_text="Ciao Francesco, come stai? Ti andrebbe una pizza sabato sera verso le 20:30?",
        date=datetime.now(timezone.utc),
        label_ids=["INBOX", "UNREAD"],
        headers={
            "From": '"Mario Rossi" <mario.rossi@gmail.com>',
            "Subject": "Ci vediamo sabato per la pizza?",
        },
    )


@pytest.fixture
def sample_email_bank() -> EmailMessage:
    """Returns a canonical EmailMessage instance for a transactional bank alert."""
    return EmailMessage(
        id="msg_trans_01",
        thread_id="th_trans_01",
        sender='"FinecoBank Notifiche" <servizi@finecobank.com>',
        recipient="francesco05.martiri@gmail.com",
        subject="Conferma bonifico SEPA disposto",
        snippet="Disposto bonifico ordinario di Euro 250,00. Codice CRO: 01928374651.",
        body_text="Le confermiamo l'avvenuta disposizione del bonifico ordinario di 250,00 Euro.",
        date=datetime.now(timezone.utc),
        label_ids=["INBOX", "UNREAD"],
        headers={
            "From": '"FinecoBank Notifiche" <servizi@finecobank.com>',
            "Subject": "Conferma bonifico SEPA disposto",
            "Auto-Submitted": "auto-generated",
        },
    )


@pytest.fixture
def sample_email_travel_candidate() -> EmailMessage:
    """Returns an email representing an emerging travel cluster."""
    return EmailMessage(
        id="msg_travel_01",
        thread_id="th_travel_01",
        sender='"Ryanair Customer Service" <it-reservations@ryanair.com>',
        recipient="francesco05.martiri@gmail.com",
        subject="La tua prenotazione volo per Madrid - #FR9823",
        snippet="Ecco la conferma della tua prenotazione voli per Madrid del 15 Novembre.",
        body_text="Conferma prenotazione volo per Madrid del 15 Novembre. Check-in online aperto.",
        date=datetime.now(timezone.utc),
        label_ids=["INBOX", "UNREAD"],
        headers={
            "From": '"Ryanair Customer Service" <it-reservations@ryanair.com>',
            "Subject": "La tua prenotazione volo per Madrid - #FR9823",
        },
    )


@pytest.fixture
def mock_gemini_client():
    """Provides a programmable mock for google.genai.Client."""
    from unittest.mock import MagicMock

    mock_client = MagicMock()
    mock_models = MagicMock()
    mock_client.models = mock_models
    return mock_client

