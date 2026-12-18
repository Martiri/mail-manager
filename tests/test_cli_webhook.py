"""tests/test_cli_webhook.py - Forwarded Telegram update handling (Cloudflare Worker webhook mode)."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

from mail_manager.cli import _process_forwarded_update


def test_forwarded_update_strips_callback_id_and_sends_feedback():
    pipeline = MagicMock()
    update = {"update_id": 1, "callback_query": {"id": "cq-123", "data": "bot:sync", "from": {"id": 1}}}

    with patch(
        "mail_manager.telegram.callback.process_telegram_callback_update",
        return_value="🔄 Sincronizzazione richiesta avviata!",
    ) as mock_proc:
        _process_forwarded_update(pipeline, json.dumps(update))

    passed_update = mock_proc.call_args.kwargs["update"]
    assert "id" not in passed_update["callback_query"]  # Worker already answered the query
    pipeline.notifier.client.send_message.assert_called_once()


def test_forwarded_update_ignores_empty_and_invalid_json():
    pipeline = MagicMock()
    _process_forwarded_update(pipeline, "")
    _process_forwarded_update(pipeline, "{not json")
    _process_forwarded_update(pipeline, json.dumps({"update_id": 2, "message": {"text": "hi"}}))
    pipeline.notifier.client.send_message.assert_not_called()
