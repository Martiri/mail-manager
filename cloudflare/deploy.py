#!/usr/bin/env python3
"""Deploy del Worker Cloudflare (cron + webhook Telegram) via API, senza Node/wrangler.

Legge da .env (chmod 600, non versionato):
  CLOUDFLARE_API_TOKEN, CLOUDFLARE_ACCOUNT_ID, GH_DISPATCH_TOKEN,
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID  (+ genera CF_WEBHOOK_SECRET se manca)

Uso: .venv/bin/python cloudflare/deploy.py [--no-webhook]
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import secrets
import sys

import httpx

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"
WORKER_NAME = "mail-manager-trigger"
GH_REPO = "Martiri/mail-manager"

# UTC: 06:00-21:40 ogni 20 min (07-22 CET / 08-23 CEST) + 2 controlli notturni.
# 48 + 2 = 50 run/giorno ~ 1500 min/mese: dentro i 2000 min gratuiti GitHub (private repo).
CRONS = ["*/20 6-21 * * *", "0 0,3 * * *"]


def load_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip("\"'")
    return env


def ensure_secret(env: dict[str, str]) -> str:
    if env.get("CF_WEBHOOK_SECRET"):
        return env["CF_WEBHOOK_SECRET"]
    secret = secrets.token_urlsafe(32)
    with open(ENV_FILE, "a", encoding="utf-8") as f:
        f.write(f"\nCF_WEBHOOK_SECRET={secret}\n")
    os.chmod(ENV_FILE, 0o600)
    return secret


def cf(client: httpx.Client, method: str, path: str, **kw) -> dict:
    r = client.request(method, f"https://api.cloudflare.com/client/v4{path}", **kw)
    data = r.json()
    if not data.get("success"):
        sys.exit(f"Cloudflare API error on {method} {path}: {json.dumps(data.get('errors'))}")
    return data


def main() -> None:
    env = load_env()
    required = [
        "CLOUDFLARE_API_TOKEN",
        "CLOUDFLARE_ACCOUNT_ID",
        "GH_DISPATCH_TOKEN",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
    ]
    missing = [k for k in required if not env.get(k)]
    if missing:
        sys.exit(f"Mancano in .env: {', '.join(missing)}")

    secret = ensure_secret(env)
    acct = env["CLOUDFLARE_ACCOUNT_ID"]
    client = httpx.Client(
        headers={"Authorization": f"Bearer {env['CLOUDFLARE_API_TOKEN']}"}, timeout=30
    )

    metadata = {
        "main_module": "worker.js",
        "compatibility_date": "2025-01-01",
        "bindings": [
            {"type": "plain_text", "name": "GH_REPO", "text": GH_REPO},
            {"type": "plain_text", "name": "GH_WORKFLOW", "text": "mail_sync.yml"},
            {"type": "plain_text", "name": "GH_REF", "text": "main"},
            {"type": "secret_text", "name": "GH_DISPATCH_TOKEN", "text": env["GH_DISPATCH_TOKEN"]},
            {"type": "secret_text", "name": "TELEGRAM_BOT_TOKEN", "text": env["TELEGRAM_BOT_TOKEN"]},
            {"type": "secret_text", "name": "TELEGRAM_CHAT_ID", "text": str(env["TELEGRAM_CHAT_ID"])},
            {"type": "secret_text", "name": "WEBHOOK_SECRET", "text": secret},
        ],
    }
    code = (ROOT / "cloudflare" / "worker.js").read_text(encoding="utf-8")
    cf(
        client,
        "PUT",
        f"/accounts/{acct}/workers/scripts/{WORKER_NAME}",
        files={
            "metadata": (None, json.dumps(metadata), "application/json"),
            "worker.js": ("worker.js", code, "application/javascript+module"),
        },
    )
    print("✅ Worker caricato")

    cf(
        client,
        "PUT",
        f"/accounts/{acct}/workers/scripts/{WORKER_NAME}/schedules",
        json=[{"cron": c} for c in CRONS],
    )
    print(f"✅ Cron impostati: {CRONS}")

    sub = cf(client, "GET", f"/accounts/{acct}/workers/subdomain")["result"] or {}
    subdomain = sub.get("subdomain")
    if not subdomain:
        subdomain = f"mailmgr-{secrets.token_hex(3)}"
        cf(client, "PUT", f"/accounts/{acct}/workers/subdomain", json={"subdomain": subdomain})
        print(f"✅ Subdomain workers.dev creato: {subdomain}")
    cf(
        client,
        "POST",
        f"/accounts/{acct}/workers/scripts/{WORKER_NAME}/subdomain",
        json={"enabled": True},
    )
    base_url = f"https://{WORKER_NAME}.{subdomain}.workers.dev"
    print(f"✅ Worker raggiungibile su {base_url}")

    if "--no-webhook" in sys.argv:
        return
    r = httpx.post(
        f"https://api.telegram.org/bot{env['TELEGRAM_BOT_TOKEN']}/setWebhook",
        json={
            "url": f"{base_url}/tg/{secret}",
            "secret_token": secret,
            "allowed_updates": ["callback_query"],
            "drop_pending_updates": False,
        },
        timeout=30,
    )
    print("✅ Webhook Telegram:", r.json().get("description"))


if __name__ == "__main__":
    main()
