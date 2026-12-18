# Project: Intelligent Serverless Gmail Management System

## Architecture

The system is an intelligent, automated, serverless Gmail management platform running 24/7 on Google Cloud Platform Free Tier (Cloud Run + Cloud Scheduler) and operable locally via CLI.

```
                           +------------------------+
                           |     Cloud Scheduler    |
                           |  (every 10-15 minutes) |
                           +-----------+------------+
                                       | HTTP POST /cron/poll
                                       v
+------------------+       +------------------------+       +------------------------+
|    Gmail API     | <---> |   Cloud Run Service    | ----> |     Gemini 2.5 Flash   |
| (OAuth 2.0 User) |       | (FastAPI / HTTP Server |       |   (Structured Output)  |
+------------------+       |       & CLI runner)    |       +------------------------+
                           +-----------+------------+
                                       |
                                       v
                           +------------------------+
                           |  Telegram Bot API      |
                           |   (@Maiil78_bot)       |
                           |  (Immediate / Digest / |
                           |   Inline Approvals)    |
                           +------------------------+
```

### Key Subsystems:
1. **Security & Configuration Layer** (`mail_manager/core/`): Enforces POSIX `0o600` permissions on secret files (`.env`, `token.json`, `credentials.json`, `state.json`), ownership `franco:franco`, and `.gitignore` integrity.
2. **Gmail API Engine** (`mail_manager/gmail/`): OAuth 2.0 flow with headless token refresh, 30-day historical bootstrap, high-efficiency incremental history polling (`users.history.list`), batch read marking (`batchModify`), and label management (`Conversazioni Personali`).
3. **Gemini AI Categorization Engine** (`mail_manager/ai/`): Official `google-genai` SDK, Pydantic V2 schemas for structured categorization (`promotions_discounts`, `personal_conversations`, `transactional_notifications`, `other`), 1-2 sentence Italian summaries, emerging category discovery with explicit human approval, and deterministic heuristic fallback.
4. **Telegram Notification Subsystem** (`mail_manager/telegram/`): Formatted HTML alerts with sender/subject/summary, scheduled digest reports with promotional neutralization metrics, interactive inline button approval for proposed categories, and connectivity ping.
5. **Pipeline Orchestrator & Deployment** (`mail_manager/pipeline.py`, `main.py`, `deploy/`): End-to-end sync workflow, dry-run simulation mode, HTTP routes for Cloud Run, `Dockerfile`, `deploy.sh` targeting permanent GCP Free Tier ($0.00/month).
6. **E2E & Unit Test Suites** (`tests/`): Comprehensive pytest suite with synthetic MIME fixtures, Gmail API mocking, Gemini AI mocking, Telegram mocking, and Tier 1-5 test coverage.

---

## Feature Inventory

| # | Feature | Description | Milestone | Source |
|---|---------|-------------|-----------|--------|
| 1 | F1: Credentials Security & Validation | Enforce chmod 600, owner franco:franco, and .gitignore for all secrets | M1 | ORIGINAL_REQUEST §R5 |
| 2 | F2: Gmail OAuth 2.0 Client & Token Refresh | User OAuth 2.0 flow with headless refresh_token persistence in token.json | M1 | ORIGINAL_REQUEST §R1 |
| 3 | F3: 30-Day Historical Bootstrap | Scan and process 30-day email history on initial bootstrap run | M1 | ORIGINAL_REQUEST §R1 |
| 4 | F4: Incremental Email Synchronization | History polling via users.history.list with timestamp fallback | M1 | ORIGINAL_REQUEST §R1 |
| 5 | F5: Label Management & Read Neutralization | Batch remove UNREAD from promotions; create/apply Conversazioni Personali | M1 | ORIGINAL_REQUEST §R1, §R2 |
| 6 | F6: Gemini AI Categorization with Pydantic V2 | Structured JSON classification into promotions, personal, transactional, other | M2 | ORIGINAL_REQUEST §R2 |
| 7 | F7: AI Email Summarization | Concise 1-2 sentence Italian summary for relevant emails | M2 | ORIGINAL_REQUEST §R2 |
| 8 | F8: Dynamic Category Discovery & Approval Proposal | Detect emerging categories and generate proposal without arbitrary label creation | M2 | ORIGINAL_REQUEST §R2 |
| 9 | F9: Heuristic Fallback Classifier | Deterministic MIME header-based classification for offline testing & fallback | M2 | ORIGINAL_REQUEST §Verification |
| 10 | F10: Telegram Client & Security Gate | Secure Telegram client for @Maiil78_bot, sender verification, HTML escaping | M3 | ORIGINAL_REQUEST §R3 |
| 11 | F11: Immediate Personal Email Alerts | Real-time notifications for personal messages with sender, subject, AI summary | M3 | ORIGINAL_REQUEST §R3 |
| 12 | F12: Scheduled Digest Reporting | Periodic reports summarizing neutralized promos, personal & transactional emails | M3 | ORIGINAL_REQUEST §R3 |
| 13 | F13: Interactive Category Approval Flow | Telegram Inline Keyboards (cat:app:<slug>) for explicit user consent | M3 | ORIGINAL_REQUEST §R2, §R3 |
| 14 | F14: Telegram Connectivity Ping Utility | Test script/command to verify bot connectivity and send test ping | M3 | ORIGINAL_REQUEST §Verification |
| 15 | F15: Integrated Pipeline & Dual-Mode CLI | Core sync engine with CLI flags: --poll, --bootstrap, --report, --ping, --dry-run | M4 | ORIGINAL_REQUEST §R4, §Verification |
| 16 | F16: Serverless HTTP Web Service | Webhook & Cloud Scheduler HTTP endpoints (/cron/poll, /cron/report, /health) | M4 | ORIGINAL_REQUEST §R4 |
| 17 | F17: Containerization & GCP Free Tier Deploy | Dockerfile (non-root), deploy.sh for Cloud Run + Scheduler, .env.example | M4 | ORIGINAL_REQUEST §R4 |
| 18 | F18: Comprehensive Test Suite (Tiers 1-4) | Pytest with synthetic MIME, Gmail/Gemini/Telegram mocks, dry-run validation | M5 | ORIGINAL_REQUEST §Verification |
| 19 | F19: Adversarial Coverage Hardening (Tier 5) | White-box stress tests, edge cases, error resilience, rate limits | M5 | Orchestration Pattern |

---

## Milestones

| # | Name | Scope | Dependencies | Status |
|---|------|-------|-------------|--------|
| 1 | M1: Core Security & Gmail API Client | Security validation, config, OAuth 2.0, bootstrap scan, incremental sync, label/read modification, unit tests | None | DONE |
| 2 | M2: Gemini AI Categorization Engine | Pydantic V2 schemas, google-genai client, batching, rate-limiting, dynamic category proposal logic, heuristic fallback, tests | M1 Interface Contracts | DONE |
| 3 | M3: Telegram Bot & Notification Subsystem | Telegram client (@Maiil78_bot), HTML escaping, immediate personal alerts, digest generator, inline approval flow, ping test, tests | M2 Interface Contracts | PLANNED |
| 4 | M4: Integrated Pipeline, CLI & Serverless Deploy | pipeline.py, main.py CLI flags, FastAPI HTTP server, Dockerfile, deploy.sh, .env.example, dry-run mode | M1, M2, M3 | PLANNED |
| 5 | M5: E2E Test Suite & Adversarial Hardening | Full synthetic MIME test suite, Tiers 1-4 requirement coverage, Tier 5 adversarial stress testing, Forensic Audit | M4 | PLANNED |

---

## Interface Contracts

### 1. `mail_manager.core.config` & `security`
- `Config`: Loaded from `.env` and environment variables:
  - `GMAIL_USER: str`
  - `TELEGRAM_BOT_TOKEN: str`
  - `TELEGRAM_CHAT_ID: int`
  - `GEMINI_API_KEY: Optional[str]`
  - `CREDENTIALS_FILE: Path` (default: `./credentials.json`)
  - `TOKEN_FILE: Path` (default: `./token.json`)
  - `STATE_FILE: Path` (default: `./data/state.json`)
- `enforce_file_permissions(path: Path) -> None`: Asserts or sets `0o600` permissions and checks `franco:franco` ownership.

### 2. `mail_manager.gmail.client`
```python
class EmailMessage(BaseModel):
    id: str
    thread_id: str
    history_id: Optional[str]
    sender: str
    recipient: str
    subject: str
    snippet: str
    body_text: str
    date: datetime
    label_ids: list[str]
    headers: dict[str, str]

class GmailClient:
    def authenticate(self, credentials_path: Path, token_path: Path) -> None: ...
    def fetch_bootstrap_messages(self, days: int = 30) -> list[EmailMessage]: ...
    def fetch_incremental_messages(self) -> tuple[list[EmailMessage], str]: ...
    def mark_as_read_batch(self, message_ids: list[str]) -> None: ...
    def apply_personal_label(self, message_id: str, label_name: str = "Conversazioni Personali") -> None: ...
    def create_label_if_missing(self, label_name: str) -> str: ...
```

### 3. `mail_manager.ai.classifier`
```python
class PrimaryCategory(str, Enum):
    PROMOTIONS_DISCOUNTS = "promotions_discounts"
    PERSONAL_CONVERSATIONS = "personal_conversations"
    TRANSACTIONAL_NOTIFICATIONS = "transactional_notifications"
    OTHER = "other"

class EmergingPatternProposal(BaseModel):
    category_slug: str
    proposed_label_name: str
    description: str
    sample_subject: str

class EmailClassificationResult(BaseModel):
    message_id: str
    primary_category: PrimaryCategory
    confidence: float
    summary: str
    reasoning: str
    emerging_proposal: Optional[EmergingPatternProposal] = None

class CategorizationEngine:
    def classify_email(self, email: EmailMessage) -> EmailClassificationResult: ...
    def classify_batch(self, emails: list[EmailMessage]) -> list[EmailClassificationResult]: ...
```

### 4. `mail_manager.telegram.bot`
```python
class TelegramNotifier:
    def send_immediate_alert(self, email: EmailMessage, classification: EmailClassificationResult) -> bool: ...
    def send_digest_report(self, stats: DigestStats, personal_summaries: list[dict], transactional_summaries: list[dict], proposals: list[EmergingPatternProposal]) -> bool: ...
    def send_category_proposal(self, proposal: EmergingPatternProposal) -> bool: ...
    def test_ping(self) -> bool: ...
```

### 5. `mail_manager.pipeline`
```python
class PipelineRunner:
    def run_sync(self, dry_run: bool = False) -> SyncResult: ...
    def run_bootstrap(self, dry_run: bool = False) -> SyncResult: ...
    def run_digest(self, dry_run: bool = False) -> bool: ...
```

---

## Code Layout

```
/home/franco/antigravity/Mail/
├── .env                        # Credentials (chmod 600, franco:franco, gitignored)
├── .env.example                # Example environment template
├── .gitignore                  # Gitignore protecting secrets and venv
├── .gcloudignore               # Cloud build ignore protecting secrets
├── Dockerfile                  # Container build for Cloud Run (non-root user)
├── Makefile                    # Standard developer workflow commands
├── pyproject.toml              # Project dependencies and tool settings
├── deploy.sh                   # GCP Cloud Run & Cloud Scheduler deployment script
├── main.py                     # CLI & Web Service entrypoint
├── mail_manager/
│   ├── __init__.py
│   ├── core/
│   │   ├── __init__.py
│   │   ├── config.py           # Configuration loader & validator
│   │   ├── security.py         # 0o600 permission enforcer & audit checks
│   │   └── state.py            # Sync state management (historyId, stats)
│   ├── gmail/
│   │   ├── __init__.py
│   │   ├── auth.py             # OAuth 2.0 flow & token refresh
│   │   ├── client.py           # Gmail API wrapper (messages, history, labels)
│   │   └── models.py           # Email message data structures
│   ├── ai/
│   │   ├── __init__.py
│   │   ├── models.py           # Pydantic V2 classification schemas
│   │   ├── classifier.py       # google-genai SDK client & batching
│   │   ├── heuristic.py        # Offline MIME fallback classifier
│   │   └── discovery.py        # Emerging category clustering & proposal logic
│   ├── telegram/
│   │   ├── __init__.py
│   │   ├── bot.py              # Telegram Bot API client (@Maiil78_bot)
│   │   ├── formatter.py        # HTML message escaping & digest formatting
│   │   └── callback.py         # Category approval callback handler
│   ├── server/
│   │   ├── __init__.py
│   │   └── app.py              # FastAPI / Starlette HTTP server for Cloud Run
│   └── pipeline.py             # End-to-end sync workflow orchestrator
└── tests/
    ├── conftest.py             # Common fixtures, mock Gmail/Gemini/Telegram
    ├── fixtures/               # Synthetic MIME emails (promo, personal, bank)
    ├── test_security.py        # Security & permission tests
    ├── test_gmail_client.py    # Gmail API mock tests
    ├── test_ai_classifier.py   # Gemini AI schema & classification tests
    ├── test_telegram_bot.py    # Telegram alert & digest tests
    ├── test_pipeline.py        # End-to-end dry-run pipeline tests
    └── test_server.py          # HTTP server & cron trigger tests
```
