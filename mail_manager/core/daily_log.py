"""Persistent daily log of automatically handled emails (for the 20:00 report)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from mail_manager.core.security import secure_read_text, secure_write_text

KEYS = ("promo_discount_items", "promo_newsletter_items", "auto_read_items")


class DailyLog:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def _load(self) -> dict[str, list[dict[str, Any]]]:
        empty: dict[str, list[dict[str, Any]]] = {k: [] for k in KEYS}
        if not self.path.exists():
            return empty
        try:
            data = json.loads(secure_read_text(self.path))
            for k in KEYS:
                empty[k] = list(data.get(k, []))
        except Exception:
            pass
        return empty

    def append(self, **items: list[dict[str, Any]]) -> None:
        data = self._load()
        for k in KEYS:
            data[k].extend(items.get(k, []))
        secure_write_text(self.path, json.dumps(data, default=str, ensure_ascii=False))

    def peek(self) -> dict[str, list[dict[str, Any]]]:
        return self._load()

    def clear(self) -> None:
        secure_write_text(self.path, json.dumps({k: [] for k in KEYS}))
