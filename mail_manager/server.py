"""Serverless HTTP Server for Google Cloud Run & Cloud Scheduler."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import logging
from typing import Any

from mail_manager.core.config import get_settings
from mail_manager.pipeline import MailPipeline
from mail_manager.telegram.callback import process_telegram_callback_update

logger = logging.getLogger("mail_manager.server")


class CloudRunHandler(BaseHTTPRequestHandler):
    """Lightweight stdlib HTTP handler for Cloud Run endpoints."""

    def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path in ("/", "/health", "/healthz"):
            self._send_json(200, {"ok": True, "service": "mail-manager", "status": "healthy"})
        else:
            self._send_json(404, {"ok": False, "error": "Not found"})

    def do_POST(self) -> None:
        settings = get_settings()
        content_len = int(self.headers.get("Content-Length", "0") or "0")
        raw_body = self.rfile.read(content_len) if content_len > 0 else b"{}"
        try:
            data = json.loads(raw_body.decode("utf-8")) if raw_body else {}
        except Exception:
            data = {}

        pipeline = MailPipeline(settings=settings)

        if self.path == "/sync":
            pipeline.poll_and_process_callbacks()
            summary = pipeline.run_cycle(bootstrap=bool(data.get("bootstrap", False)))
            self._send_json(
                200,
                {
                    "ok": True,
                    "processed": summary.processed_count,
                    "promotions_neutralized": summary.promotions_neutralized,
                    "personal_detected": summary.personal_detected,
                    "transactional_detected": summary.transactional_detected,
                },
            )
        elif self.path.startswith("/digest"):
            if "type=weekly" in self.path or data.get("digest_type") == "weekly":
                digest_type = "weekly"
            elif "type=morning" in self.path or data.get("digest_type") == "morning":
                digest_type = "morning"
            else:
                digest_type = "evening"
            summary = pipeline.run_cycle(send_digest=True, digest_type=digest_type)
            self._send_json(200, {"ok": True, "digest_sent": summary.digest_sent, "digest_type": digest_type})
        elif self.path == "/webhook/telegram":
            pipeline.ensure_authenticated()
            res = process_telegram_callback_update(
                update=data,
                gmail_client=pipeline.gmail,
                tracker=pipeline.discovery_tracker,
                bot_client=pipeline.notifier.client,
            )
            self._send_json(200, {"ok": True, "handled": res is not None, "result": res})
        else:
            self._send_json(404, {"ok": False, "error": "Endpoint not found"})


def run_server() -> None:
    settings = get_settings()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    server = HTTPServer(("0.0.0.0", settings.PORT), CloudRunHandler)
    logger.info("Starting Cloud Run HTTP server on port %d...", settings.PORT)
    server.serve_forever()


if __name__ == "__main__":
    run_server()
