"""Utility script to generate or refresh Gmail OAuth 2.0 token.json.

Run this script locally on a machine with a web browser:
    python scripts/generate_token.py [--credentials path/to/credentials.json]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from google_auth_oauthlib.flow import InstalledAppFlow

GMAIL_SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate Gmail OAuth token.json for Mail Manager")
    parser.add_argument(
        "--credentials",
        "-c",
        type=Path,
        default=Path("credentials.json"),
        help="Path to Google Cloud OAuth 2.0 Client credentials.json file (default: credentials.json)",
    )
    parser.add_argument(
        "--output",
        "-o",
        type=Path,
        default=Path("token.json"),
        help="Destination path for generated token.json (default: token.json)",
    )
    args = parser.parse_args()

    if not args.credentials.exists():
        print(f"❌ Errore: File credenziali non trovato in '{args.credentials}'", file=sys.stderr)
        print("Scarica il file OAuth Client ID (Desktop App) da Google Cloud Console e salvalo come 'credentials.json'.", file=sys.stderr)
        return 1

    print(f"🔑 Avvio flusso OAuth 2.0 locale con credenziali: {args.credentials}")
    print("Si aprirà una finestra del browser per autorizzare l'accesso Gmail.")
    print("Assicurati di accedere con l'account francesco05.martiri@gmail.com")

    flow = InstalledAppFlow.from_client_secrets_file(
        str(args.credentials),
        scopes=GMAIL_SCOPES,
    )

    creds = flow.run_local_server(
        port=0,
        prompt="consent",
        access_type="offline",
    )

    token_json_str = creds.to_json()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(token_json_str)
    try:
        args.output.chmod(0o600)
    except OSError:
        pass

    print(f"\n✅ Token salvato con successo in: {args.output}")
    print("\n" + "=" * 60)
    print("COPIA IL TESTO SOTTOSTANTE NEL SEGRETO GITHUB 'GMAIL_TOKEN_JSON':")
    print("=" * 60)
    # Output compact single-line JSON representation
    compact_json = json.dumps(json.loads(token_json_str))
    print(compact_json)
    print("=" * 60 + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
