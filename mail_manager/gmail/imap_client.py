"""IMAP client for Gmail using Google App Passwords (no OAuth expiration).

Provides a drop-in replacement for GmailClient to access Gmail 24/7 without
the 7-day token expiration associated with unverified OAuth testing apps.
"""

from __future__ import annotations

import email
from email.header import decode_header
from email.utils import parsedate_to_datetime
import imaplib
import logging
import re
import socket
import ssl
from datetime import datetime, timezone, timedelta
from typing import Any, Optional

from mail_manager.gmail.models import EmailMessage, HTMLTextExtractor

logger = logging.getLogger(__name__)

IMAP_HOST = "imap.gmail.com"
IMAP_PORT = 993


def decode_mime_header(raw_header: Optional[str]) -> str:
    """Decodes RFC 2047 MIME encoded-word headers into a UTF-8 string."""
    if not raw_header:
        return ""
    decoded_parts = []
    try:
        parts = decode_header(raw_header)
        for content, encoding in parts:
            if isinstance(content, bytes):
                try:
                    decoded_parts.append(content.decode(encoding or "utf-8", errors="replace"))
                except (LookupError, UnicodeDecodeError):
                    decoded_parts.append(content.decode("utf-8", errors="replace"))
            else:
                decoded_parts.append(str(content))
        return "".join(decoded_parts)
    except Exception:
        return str(raw_header)


def encode_modified_utf7(s: str) -> str:
    """Encodes a string to RFC 3501 modified UTF-7 for IMAP mailbox and label names."""
    import binascii

    res: list[str] = []
    b64_buffer: list[str] = []

    def flush_b64() -> None:
        if b64_buffer:
            utf16_bytes = "".join(b64_buffer).encode("utf-16-be")
            b64 = binascii.b2a_base64(utf16_bytes).decode("ascii").rstrip("\n=")
            b64 = b64.replace("/", ",")
            res.append("&" + b64 + "-")
            b64_buffer.clear()

    for ch in s:
        code = ord(ch)
        if 0x20 <= code <= 0x7E:
            flush_b64()
            if ch == "&":
                res.append("&-")
            else:
                res.append(ch)
        else:
            b64_buffer.append(ch)
    flush_b64()
    return "".join(res)


def decode_modified_utf7(s: str) -> str:
    """Decodes an RFC 3501 modified UTF-7 string from IMAP mailbox and label names."""
    import binascii

    res: list[str] = []
    i = 0
    while i < len(s):
        if s[i] == "&":
            end = s.find("-", i + 1)
            if end == -1:
                res.append(s[i:])
                break
            if end == i + 1:
                res.append("&")
            else:
                b64 = s[i + 1 : end].replace(",", "/")
                b64 += "=" * ((4 - len(b64) % 4) % 4)
                try:
                    utf16 = binascii.a2b_base64(b64).decode("utf-16-be", errors="replace")
                    res.append(utf16)
                except Exception:
                    res.append(s[i : end + 1])
            i = end + 1
        else:
            res.append(s[i])
            i += 1
    return "".join(res)


class ImapClientError(Exception):
    """Base exception for IMAP client failures."""
    pass


class ImapAuthenticationError(ImapClientError):
    """Raised when IMAP login fails (bad user or app password)."""
    pass


class ImapGmailClient:
    """High-level client for interacting with Gmail via IMAP with Google App Passwords.

    Implements the same operational interface as GmailClient for seamless drop-in
    use within MailPipeline.
    """

    def __init__(
        self,
        user_email: str = "francesco05.martiri@gmail.com",
        app_password: Optional[str] = None,
        dry_run: bool = False,
    ) -> None:
        self.user_email = user_email
        self.user_id = user_email
        self.app_password = app_password.replace(" ", "") if app_password else ""
        self.dry_run = dry_run
        self._imap: Optional[imaplib.IMAP4_SSL] = None
        self._all_mail_folder: Optional[str] = None
        self._label_cache: set[str] = set()

    @property
    def service(self) -> Any:
        """Compatibility property mimicking GmailClient.service for pipeline checks."""
        return self._imap

    def authenticate(self, credentials_path: Any = None, token_path: Any = None) -> bool:
        """Connects and authenticates to Gmail IMAP via SSL using the App Password."""
        if not self.app_password:
            raise ImapAuthenticationError(
                "GMAIL_APP_PASSWORD non configurata. Genera una password per le app da "
                "https://myaccount.google.com/apppasswords e impostala come variabile d'ambiente o GitHub Secret."
            )

        try:
            logger.info("Connessione a %s:%d via IMAP SSL...", IMAP_HOST, IMAP_PORT)
            ctx = ssl.create_default_context()
            self._imap = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT, ssl_context=ctx)
            typ, data = self._imap.login(self.user_email, self.app_password)
            if typ != "OK":
                raise ImapAuthenticationError(f"Login IMAP fallito per {self.user_email}: {data}")
            logger.info("Autenticazione IMAP completata con successo per %s", self.user_email)
            self._detect_all_mail_folder()
            return True
        except (imaplib.IMAP4.error, socket.error) as err:
            logger.error("Errore di autenticazione o connessione IMAP: %s", err)
            raise ImapAuthenticationError(
                f"Impossibile accedere a Gmail via IMAP: {err}. "
                "Verifica che IMAP sia abilitato nelle impostazioni di Gmail e che la password per le app sia corretta."
            ) from err

    def ensure_connected(self) -> imaplib.IMAP4_SSL:
        """Ensures the IMAP session is active and re-authenticates if disconnected."""
        if self._imap is not None:
            try:
                status, _ = self._imap.noop()
                if status == "OK":
                    return self._imap
            except Exception:
                pass
        self.authenticate()
        if self._imap is None:
            raise ImapClientError("Connessione IMAP non disponibile.")
        return self._imap

    def _detect_all_mail_folder(self) -> str:
        """Finds the localized name for '[Gmail]/All Mail' using SPECIAL-USE or common names."""
        if self._all_mail_folder:
            return self._all_mail_folder

        imap = self._imap if self._imap is not None else self.ensure_connected()
        status, folder_list = imap.list()
        all_mail_name = None

        if status == "OK" and folder_list:
            for item in folder_list:
                decoded = item.decode("utf-8", errors="replace") if isinstance(item, bytes) else str(item)
                # Check for RFC 6154 \All flag
                if "\\All" in decoded:
                    # Extract folder name in quotes or after delimiter
                    match = re.search(r'"([^"]+)"$', decoded) or re.search(r'([^\s]+)$', decoded)
                    if match:
                        all_mail_name = match.group(1)
                        break

        # Fallback candidates
        if not all_mail_name:
            candidates = [
                '"[Gmail]/Tutti i messaggi"',
                '"[Gmail]/All Mail"',
                "[Gmail]/Tutti i messaggi",
                "[Gmail]/All Mail",
                "INBOX",
            ]
            for cand in candidates:
                try:
                    res, _ = imap.select(cand, readonly=True)
                    if res == "OK":
                        all_mail_name = cand
                        break
                except Exception:
                    continue

        if all_mail_name:
            clean = all_mail_name.strip('"')
            self._all_mail_folder = f'"{clean}"'
        else:
            self._all_mail_folder = "INBOX"

        logger.debug("Cartella principale rilevata per IMAP: %s", self._all_mail_folder)
        return self._all_mail_folder

    def _select_folder(self, folder: Optional[str] = None, readonly: bool = True) -> tuple[str, list[bytes]]:
        """Safely selects or examines a mailbox ensuring proper IMAP quoted-string syntax."""
        imap = self.ensure_connected()
        raw_target = folder or self._detect_all_mail_folder()
        clean = raw_target.strip('"')
        quoted = f'"{clean}"'
        try:
            status, data = imap.select(quoted, readonly=readonly)
            if status == "OK":
                return status, data
        except Exception:
            pass
        try:
            status, data = imap.select(clean, readonly=readonly)
            if status == "OK":
                return status, data
        except Exception:
            pass
        return imap.select("INBOX", readonly=readonly)

    def verify_account(self, expected_email: Optional[str] = None) -> bool:
        """Verifies that the authenticated user matches the expected email address."""
        expected = (expected_email or self.user_email).strip().lower()
        actual = self.user_email.strip().lower()
        if expected != actual:
            raise ImapAuthenticationError(f"Account mismatch: atteso {expected}, configurato {actual}")
        return True

    def get_profile(self) -> dict[str, Any]:
        """Returns metadata consistent with GmailClient.get_profile."""
        imap = self.ensure_connected()
        status, data = self._select_folder(readonly=True)
        total = int(data[0]) if status == "OK" and data and data[0] else 0

        # Use UIDNEXT as the history baseline indicator
        uid_next = "0"
        all_folder = self._detect_all_mail_folder()
        try:
            status, res = imap.status(all_folder, "(UIDNEXT)")
            if status == "OK" and res and res[0]:
                raw = res[0].decode("utf-8", errors="replace") if isinstance(res[0], bytes) else str(res[0])
                m = re.search(r"UIDNEXT\s+(\d+)", raw)
                if m:
                    uid_next = m.group(1)
        except Exception:
            pass

        return {
            "emailAddress": self.user_email,
            "messagesTotal": total,
            "threadsTotal": total,
            "historyId": uid_next,
        }

    def _parse_imap_message(self, raw_bytes: bytes, uid: str, flags: str = "", labels: list[str] | None = None) -> Optional[EmailMessage]:
        """Parses raw RFC 822 email bytes into an EmailMessage instance."""
        try:
            msg = email.message_from_bytes(raw_bytes)
        except Exception as err:
            logger.warning("Errore nel parsing del messaggio UID %s: %s", uid, err)
            return None

        # Headers
        sender = decode_mime_header(msg.get("From", "Unknown"))
        recipient = decode_mime_header(msg.get("To", self.user_email))
        subject = decode_mime_header(msg.get("Subject", "(Senza Oggetto)"))

        # Date parsing
        date_header = msg.get("Date")
        try:
            parsed_dt = parsedate_to_datetime(date_header) if date_header else datetime.now(timezone.utc)
            if parsed_dt.tzinfo is None:
                parsed_dt = parsed_dt.replace(tzinfo=timezone.utc)
            else:
                parsed_dt = parsed_dt.astimezone(timezone.utc)
        except Exception:
            parsed_dt = datetime.now(timezone.utc)

        # Body extraction
        plain_parts: list[str] = []
        html_parts: list[str] = []

        if msg.is_multipart():
            for part in msg.walk():
                ctype = part.get_content_type()
                disp = str(part.get("Content-Disposition", ""))
                if "attachment" in disp:
                    continue
                try:
                    payload = part.get_payload(decode=True)
                    if not payload:
                        continue
                    charset = part.get_content_charset() or "utf-8"
                    text = payload.decode(charset, errors="replace")
                    if ctype == "text/plain":
                        plain_parts.append(text)
                    elif ctype == "text/html":
                        html_parts.append(text)
                except Exception:
                    continue
        else:
            try:
                payload = msg.get_payload(decode=True)
                if payload:
                    charset = msg.get_content_charset() or "utf-8"
                    text = payload.decode(charset, errors="replace")
                    if msg.get_content_type() == "text/html":
                        html_parts.append(text)
                    else:
                        plain_parts.append(text)
            except Exception:
                pass

        if plain_parts:
            full_body = "\n".join(plain_parts).strip()
        elif html_parts:
            extractor = HTMLTextExtractor()
            extractor.feed("\n".join(html_parts))
            full_body = extractor.get_text()
        else:
            full_body = ""

        # Limit body text length for LLM context limits
        snippet = full_body[:180].replace("\n", " ").strip()
        body_text = full_body[:3000].strip()

        # Build normalized headers
        headers_dict: dict[str, str] = {}
        for k, v in msg.items():
            headers_dict[k.lower()] = str(v)

        # Message ID (use X-GM-MSGID if available, else derive hex from Message-ID or UID)
        return EmailMessage(
            id=uid,
            thread_id=uid,
            history_id=None,
            sender=sender,
            recipient=recipient,
            subject=subject,
            snippet=snippet,
            body_text=body_text,
            date=parsed_dt,
            label_ids=labels or [],
            headers=headers_dict,
        )

    def fetch_bootstrap_messages(self, days: int = 30, page_size: int = 100) -> list[EmailMessage]:
        """Scans and retrieves email messages from the last N days."""
        imap = self.ensure_connected()
        self._select_folder(readonly=True)

        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%d-%b-%Y")
        logger.info("Avvio scansione bootstrap IMAP (SINCE %s)...", cutoff)

        status, data = imap.uid("SEARCH", None, f'(SINCE {cutoff})')
        if status != "OK" or not data or not data[0]:
            logger.info("Nessun messaggio trovato per il periodo indicato.")
            return []

        uids = data[0].split()
        logger.info("Trovati %d messaggi totali nel periodo di bootstrap", len(uids))

        # Sort newest first, limit to page_size
        uids.reverse()
        selected_uids = uids[:page_size]

        messages: list[EmailMessage] = []
        for uid_bytes in selected_uids:
            uid_str = uid_bytes.decode("ascii")
            try:
                res, fetch_data = imap.uid("FETCH", uid_str, "(BODY.PEEK[] X-GM-MSGID X-GM-LABELS)")
                if res != "OK" or not fetch_data:
                    continue

                raw_email = None
                labels: list[str] = []
                canonical_id = uid_str

                for item in fetch_data:
                    if isinstance(item, tuple) and len(item) == 2:
                        raw_email = item[1]
                        meta = item[0].decode("utf-8", errors="replace")
                        # Check X-GM-MSGID to match Gmail API format
                        m_id = re.search(r"X-GM-MSGID\s+(\d+)", meta)
                        if m_id:
                            canonical_id = hex(int(m_id.group(1)))[2:]
                        # Parse labels
                        m_lbl = re.search(r"X-GM-LABELS\s+\((.*?)\)", meta)
                        if m_lbl:
                            labels = [lbl.strip('"') for lbl in m_lbl.group(1).split()]

                if raw_email:
                    email_obj = self._parse_imap_message(raw_email, uid=canonical_id, labels=labels)
                    if email_obj:
                        messages.append(email_obj)
            except Exception as err:
                logger.warning("Errore nel recupero messaggio UID %s: %s", uid_str, err)

        logger.info("Scansione bootstrap completata: recuperati %d messaggi", len(messages))
        return messages

    def fetch_incremental_messages(
        self,
        last_history_id: Optional[str] = None,
        last_sync_timestamp: Optional[float] = None,
        max_messages: int = 100,
    ) -> tuple[list[EmailMessage], str]:
        """Fetches newly arrived messages since the last synchronization timestamp."""
        imap = self.ensure_connected()
        self._select_folder(readonly=True)

        # Default to messages from the last 2 days if no timestamp is provided
        if last_sync_timestamp and last_sync_timestamp > 0:
            dt = datetime.fromtimestamp(last_sync_timestamp, tz=timezone.utc) - timedelta(hours=6)
        else:
            dt = datetime.now(timezone.utc) - timedelta(days=2)

        since_str = dt.strftime("%d-%b-%Y")
        status, data = imap.uid("SEARCH", None, f'(SINCE {since_str})')
        if status != "OK" or not data or not data[0]:
            return [], last_history_id or "0"

        uids = data[0].split()
        uids.reverse()
        selected_uids = uids[:max_messages]

        messages: list[EmailMessage] = []
        latest_uid = last_history_id or "0"

        for uid_bytes in selected_uids:
            uid_str = uid_bytes.decode("ascii")
            try:
                res, fetch_data = imap.uid("FETCH", uid_str, "(BODY.PEEK[] X-GM-MSGID X-GM-LABELS)")
                if res != "OK" or not fetch_data:
                    continue

                raw_email = None
                labels: list[str] = []
                canonical_id = uid_str

                for item in fetch_data:
                    if isinstance(item, tuple) and len(item) == 2:
                        raw_email = item[1]
                        meta = item[0].decode("utf-8", errors="replace")
                        m_id = re.search(r"X-GM-MSGID\s+(\d+)", meta)
                        if m_id:
                            canonical_id = hex(int(m_id.group(1)))[2:]
                        m_lbl = re.search(r"X-GM-LABELS\s+\((.*?)\)", meta)
                        if m_lbl:
                            labels = [lbl.strip('"') for lbl in m_lbl.group(1).split()]

                if raw_email:
                    email_obj = self._parse_imap_message(raw_email, uid=canonical_id, labels=labels)
                    if email_obj:
                        messages.append(email_obj)
            except Exception as err:
                logger.warning("Errore nel recupero incrementale UID %s: %s", uid_str, err)

        if uids:
            latest_uid = uids[0].decode("ascii")

        return messages, latest_uid

    def fetch_inbox_messages(self, days: int = 30, max_messages: int = 500) -> list[EmailMessage]:
        """Scans and retrieves email messages currently in the INBOX folder."""
        imap = self.ensure_connected()
        self._select_folder("INBOX", readonly=True)

        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%d-%b-%Y")
        logger.info("Avvio scansione INBOX IMAP (SINCE %s)...", cutoff)

        status, data = imap.uid("SEARCH", None, f'(SINCE {cutoff})')
        if status != "OK" or not data or not data[0]:
            logger.info("Nessun messaggio trovato in INBOX per il periodo indicato.")
            return []

        uids = data[0].split()
        logger.info("Trovati %d messaggi in INBOX negli ultimi %d giorni", len(uids), days)
        uids.reverse()
        selected_uids = uids[:max_messages]

        messages: list[EmailMessage] = []
        for uid_bytes in selected_uids:
            uid_str = uid_bytes.decode("ascii")
            try:
                res, fetch_data = imap.uid("FETCH", uid_str, "(BODY.PEEK[] X-GM-MSGID X-GM-LABELS)")
                if res != "OK" or not fetch_data:
                    continue

                raw_email = None
                labels: list[str] = []
                canonical_id = uid_str

                for item in fetch_data:
                    if isinstance(item, tuple) and len(item) == 2:
                        raw_email = item[1]
                        meta = item[0].decode("utf-8", errors="replace")
                        m_id = re.search(r"X-GM-MSGID\s+(\d+)", meta)
                        if m_id:
                            canonical_id = hex(int(m_id.group(1)))[2:]
                        m_lbl = re.search(r"X-GM-LABELS\s+\((.*?)\)", meta)
                        if m_lbl:
                            labels = [decode_modified_utf7(lbl.strip('"')) for lbl in m_lbl.group(1).split()]

                if raw_email:
                    email_obj = self._parse_imap_message(raw_email, uid=canonical_id, labels=labels)
                    if email_obj:
                        messages.append(email_obj)
            except Exception as err:
                logger.warning("Errore recupero email INBOX UID %s: %s", uid_str, err)

        logger.info("Recuperati %d messaggi da INBOX", len(messages))
        return messages

    def _resolve_imap_uid_for_message_id(self, message_id: str) -> Optional[str]:
        """Resolves a canonical hex message_id to an IMAP UID in _all_mail_folder using X-GM-MSGID."""
        imap = self.ensure_connected()
        self._select_folder(readonly=False)
        try:
            # If it's a 64-bit hex message ID (e.g. 1a1c0090c65a1bd6)
            if len(message_id) >= 10 and re.match(r"^[0-9a-fA-F]+$", message_id):
                decimal_id = str(int(message_id, 16))
                status, data = imap.uid("SEARCH", None, f"X-GM-MSGID {decimal_id}")
                if status == "OK" and data and data[0]:
                    return data[0].split()[-1].decode("ascii")

            # If it's an integer UID
            if message_id.isdigit():
                status, data = imap.uid("SEARCH", None, f"UID {message_id}")
                if status == "OK" and data and data[0]:
                    return message_id

            # Fallback hex search
            if re.match(r"^[0-9a-fA-F]+$", message_id):
                decimal_id = str(int(message_id, 16))
                status, data = imap.uid("SEARCH", None, f"X-GM-MSGID {decimal_id}")
                if status == "OK" and data and data[0]:
                    return data[0].split()[-1].decode("ascii")
        except Exception as err:
            logger.debug("Errore risoluzione UID per %s: %s", message_id, err)
        return None

    def mark_as_read_batch(self, message_ids: list[str], chunk_size: int = 100) -> None:
        """Marks specified messages as read by adding the \\Seen flag."""
        if not message_ids:
            return
        if self.dry_run:
            logger.info("[DRY-RUN] Contrassegno come lette %d email via IMAP", len(message_ids))
            return

        imap = self.ensure_connected()
        self._select_folder(readonly=False)

        resolved_uids: list[str] = []
        for mid in message_ids:
            uid = self._resolve_imap_uid_for_message_id(mid)
            if uid:
                resolved_uids.append(uid)

        if not resolved_uids:
            return

        for i in range(0, len(resolved_uids), chunk_size):
            chunk = resolved_uids[i : i + chunk_size]
            uid_set = ",".join(chunk)
            try:
                imap.uid("STORE", uid_set, "+FLAGS", "(\\Seen)")
            except Exception as err:
                logger.warning("Errore marcatura letto chunk UID %s: %s", uid_set, err)

        logger.info("IMAP: Contrassegnate come lette %d/%d email", len(resolved_uids), len(message_ids))

    def apply_personal_label(self, message_id: str, label_name: str = "Conversazioni Personali") -> None:
        """Applies a user label to a specific email message."""
        if self.dry_run:
            logger.info("[DRY-RUN] Applicazione etichetta '%s' a email %s via IMAP", label_name, message_id)
            return

        imap = self.ensure_connected()
        self._select_folder(readonly=False)

        uid = self._resolve_imap_uid_for_message_id(message_id)
        if uid:
            try:
                clean_label = self.get_or_create_label(label_name)
                encoded_label = encode_modified_utf7(clean_label)
                # Add label using Gmail extension X-GM-LABELS with modified UTF-7 encoding
                imap.uid("STORE", uid, "+X-GM-LABELS", f'("{encoded_label}")')
                logger.info("IMAP: Applicata etichetta '%s' a email %s", clean_label, message_id)
            except Exception as err:
                logger.warning("Impossibile applicare etichetta '%s' a email %s: %s", label_name, message_id, err)

    def get_or_create_label(self, label_name: str) -> str:
        """Ensures that a label exists in Gmail."""
        clean_name = label_name.replace('"', "").strip()
        if not clean_name:
            raise ImapClientError("Nome etichetta non valido.")

        if clean_name in self._label_cache:
            return clean_name

        if self.dry_run:
            logger.info("[DRY-RUN] Creazione etichetta '%s' via IMAP", clean_name)
            self._label_cache.add(clean_name)
            return clean_name

        imap = self.ensure_connected()
        encoded_label = encode_modified_utf7(clean_name)
        try:
            res = imap.create(f'"{encoded_label}"')
            if isinstance(res, tuple) and len(res) >= 1:
                status = res[0]
                if status != "OK" and "ALREADYEXISTS" not in str(res).upper():
                    raise ImapClientError(f"Impossibile creare l'etichetta IMAP '{clean_name}': {res}")
        except imaplib.IMAP4.error as err:
            if "ALREADYEXISTS" not in str(err).upper():
                raise ImapClientError(f"Errore IMAP creazione etichetta '{clean_name}': {err}") from err

        self._label_cache.add(clean_name)
        return clean_name

    # Interface alias matching GmailClient
    create_label_if_missing = get_or_create_label

    def archive_and_label_batch(
        self,
        message_ids: list[str],
        label_name: Optional[str] = None,
        remove_inbox: bool = True,
        chunk_size: int = 100,
    ) -> None:
        """Archives messages from INBOX, applies a label, and marks them as read."""
        if not message_ids:
            return
        if self.dry_run:
            logger.info("[DRY-RUN] Archiviazione e etichettatura per %d email via IMAP", len(message_ids))
            return

        imap = self.ensure_connected()
        self._select_folder(readonly=False)

        encoded_label = None
        if label_name:
            self.get_or_create_label(label_name)
            encoded_label = encode_modified_utf7(label_name)

        resolved_uids: list[str] = []
        for mid in message_ids:
            uid = self._resolve_imap_uid_for_message_id(mid)
            if uid:
                resolved_uids.append(uid)
            else:
                logger.debug("UID non risolto per email %s", mid)

        if not resolved_uids:
            return

        for i in range(0, len(resolved_uids), chunk_size):
            chunk = resolved_uids[i : i + chunk_size]
            uid_set = ",".join(chunk)

            # 1. Mark as read
            try:
                imap.uid("STORE", uid_set, "+FLAGS", "(\\Seen)")
            except Exception as err:
                logger.warning("Errore marcatura letto chunk UID %s: %s", uid_set, err)

            # 2. Add label if specified
            if encoded_label:
                try:
                    imap.uid("STORE", uid_set, "+X-GM-LABELS", f'("{encoded_label}")')
                except Exception as err:
                    logger.warning("Errore aggiunta etichetta '%s' chunk UID %s: %s", label_name, uid_set, err)

            # 3. Remove from Inbox (archive) - System atom \Inbox without quotes
            if remove_inbox:
                try:
                    imap.uid("STORE", uid_set, "-X-GM-LABELS", r"(\Inbox)")
                except Exception as err:
                    logger.warning("Errore rimozione da Inbox chunk UID %s: %s", uid_set, err)

        logger.info(
            "IMAP: Archiviate %d/%d email (label='%s', remove_inbox=%s)",
            len(resolved_uids),
            len(message_ids),
            label_name,
            remove_inbox,
        )

    # Alias for pipeline compatibility
    archive_and_label_promotions_batch = archive_and_label_batch
