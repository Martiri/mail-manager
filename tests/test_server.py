"""tests/test_server.py - Tests for CloudRunHandler endpoints."""

from __future__ import annotations

import io
import json
from unittest.mock import MagicMock, patch

from mail_manager.server import CloudRunHandler


def test_server_health_check():
    """GET /health returns 200 and healthy JSON."""
    mock_request = MagicMock()
    mock_wfile = io.BytesIO()

    with patch.object(CloudRunHandler, "__init__", lambda self, *args, **kwargs: None):
        handler = CloudRunHandler()
        handler.path = "/health"
        handler.wfile = mock_wfile
        handler.send_response = MagicMock()
        handler.send_header = MagicMock()
        handler.end_headers = MagicMock()

        handler.do_GET()

        handler.send_response.assert_called_once_with(200)
        output = json.loads(mock_wfile.getvalue().decode("utf-8"))
        assert output["ok"] is True
        assert output["status"] == "healthy"


def test_server_webhook_telegram_valid_dispatch():
    """POST /webhook/telegram calls process_telegram_callback_update correctly."""
    payload = {
        "update_id": 12345,
        "callback_query": {
            "id": "cb_01",
            "from": {"id": 234474143},
            "data": "cat:app:ryanair",
        },
    }
    raw_body = json.dumps(payload).encode("utf-8")
    mock_rfile = io.BytesIO(raw_body)
    mock_wfile = io.BytesIO()

    with patch.object(CloudRunHandler, "__init__", lambda self, *args, **kwargs: None):
        handler = CloudRunHandler()
        handler.path = "/webhook/telegram"
        handler.headers = {"Content-Length": str(len(raw_body))}
        handler.rfile = mock_rfile
        handler.wfile = mock_wfile
        handler.send_response = MagicMock()
        handler.send_header = MagicMock()
        handler.end_headers = MagicMock()

        with patch("mail_manager.server.MailPipeline") as mock_pipeline_cls:
            mock_pipeline = MagicMock()
            mock_pipeline_cls.return_value = mock_pipeline
            with patch(
                "mail_manager.server.process_telegram_callback_update",
                return_value="✅ Categoria approvata!",
            ) as mock_cb:
                handler.do_POST()

                mock_pipeline.ensure_authenticated.assert_called_once()
                mock_cb.assert_called_once_with(
                    update=payload,
                    gmail_client=mock_pipeline.gmail,
                    tracker=mock_pipeline.discovery_tracker,
                    bot_client=mock_pipeline.notifier.client,
                )
                handler.send_response.assert_called_once_with(200)
                output = json.loads(mock_wfile.getvalue().decode("utf-8"))
                assert output["ok"] is True
                assert output["handled"] is True
                assert output["result"] == "✅ Categoria approvata!"


def test_server_digest_endpoint_morning():
    """POST /digest?type=morning triggers run_cycle with digest_type='morning'."""
    mock_wfile = io.BytesIO()

    with patch.object(CloudRunHandler, "__init__", lambda self, *args, **kwargs: None):
        handler = CloudRunHandler()
        handler.path = "/digest?type=morning"
        handler.headers = {"Content-Length": "0"}
        handler.rfile = io.BytesIO(b"")
        handler.wfile = mock_wfile
        handler.send_response = MagicMock()
        handler.send_header = MagicMock()
        handler.end_headers = MagicMock()

        with patch("mail_manager.server.MailPipeline") as mock_pipeline_cls:
            mock_pipeline = MagicMock()
            mock_pipeline.run_cycle.return_value = MagicMock(digest_sent=True)
            mock_pipeline_cls.return_value = mock_pipeline

            handler.do_POST()

            mock_pipeline.run_cycle.assert_called_once_with(send_digest=True, digest_type="morning")
            handler.send_response.assert_called_once_with(200)
            output = json.loads(mock_wfile.getvalue().decode("utf-8"))
            assert output["ok"] is True
            assert output["digest_type"] == "morning"


def test_server_digest_endpoint_evening():
    """POST /digest with JSON payload triggers run_cycle with specified digest_type."""
    payload = {"digest_type": "evening"}
    raw_body = json.dumps(payload).encode("utf-8")
    mock_rfile = io.BytesIO(raw_body)
    mock_wfile = io.BytesIO()

    with patch.object(CloudRunHandler, "__init__", lambda self, *args, **kwargs: None):
        handler = CloudRunHandler()
        handler.path = "/digest"
        handler.headers = {"Content-Length": str(len(raw_body))}
        handler.rfile = mock_rfile
        handler.wfile = mock_wfile
        handler.send_response = MagicMock()
        handler.send_header = MagicMock()
        handler.end_headers = MagicMock()

        with patch("mail_manager.server.MailPipeline") as mock_pipeline_cls:
            mock_pipeline = MagicMock()
            mock_pipeline.run_cycle.return_value = MagicMock(digest_sent=True)
            mock_pipeline_cls.return_value = mock_pipeline

            handler.do_POST()

            mock_pipeline.run_cycle.assert_called_once_with(send_digest=True, digest_type="evening")
            handler.send_response.assert_called_once_with(200)
            output = json.loads(mock_wfile.getvalue().decode("utf-8"))
            assert output["ok"] is True
            assert output["digest_type"] == "evening"


def test_server_digest_endpoint_weekly():
    """POST /digest?type=weekly triggers run_cycle with digest_type='weekly'."""
    mock_wfile = io.BytesIO()

    with patch.object(CloudRunHandler, "__init__", lambda self, *args, **kwargs: None):
        handler = CloudRunHandler()
        handler.path = "/digest?type=weekly"
        handler.headers = {"Content-Length": "0"}
        handler.rfile = io.BytesIO(b"")
        handler.wfile = mock_wfile
        handler.send_response = MagicMock()
        handler.send_header = MagicMock()
        handler.end_headers = MagicMock()

        with patch("mail_manager.server.MailPipeline") as mock_pipeline_cls:
            mock_pipeline = MagicMock()
            mock_pipeline.run_cycle.return_value = MagicMock(digest_sent=True)
            mock_pipeline_cls.return_value = mock_pipeline

            handler.do_POST()

            mock_pipeline.run_cycle.assert_called_once_with(send_digest=True, digest_type="weekly")
            handler.send_response.assert_called_once_with(200)
            output = json.loads(mock_wfile.getvalue().decode("utf-8"))
            assert output["ok"] is True
            assert output["digest_type"] == "weekly"


