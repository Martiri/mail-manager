#!/usr/bin/env bash
set -euo pipefail

# Script di deploy automatico su Google Cloud Run + Cloud Scheduler (100% Free Tier)
PROJECT_ID="${GCP_PROJECT_ID:-$(gcloud config get-value project 2>/dev/null || true)}"
REGION="${GCP_REGION:-europe-west1}"
SERVICE_NAME="gmail-telegram-assistant"

if [ -z "$PROJECT_ID" ]; then
  echo "❌ Errore: Imposta GCP_PROJECT_ID oppure esegui 'gcloud config set project <PROJECT_ID>'"
  exit 1
fi

echo "🚀 Avvio deploy di $SERVICE_NAME nel progetto $PROJECT_ID ($REGION)..."

gcloud services enable run.googleapis.com cloudscheduler.googleapis.com cloudbuild.googleapis.com --project "$PROJECT_ID"

TOKEN_JSON_CONTENT=$(cat token.json | tr -d '\n')
source .env

gcloud run deploy "$SERVICE_NAME" \
  --source . \
  --region "$REGION" \
  --project "$PROJECT_ID" \
  --memory 256Mi \
  --cpu 1 \
  --min-instances 0 \
  --max-instances 1 \
  --no-allow-unauthenticated \
  --set-env-vars "GMAIL_USER=${GMAIL_USER},TELEGRAM_BOT_TOKEN=${TELEGRAM_BOT_TOKEN},TELEGRAM_CHAT_ID=${TELEGRAM_CHAT_ID},GEMINI_API_KEY=${GEMINI_API_KEY},GMAIL_TOKEN_JSON=${TOKEN_JSON_CONTENT}"

echo "✅ Servizio Cloud Run deployato con successo nel Free Tier!"

SERVICE_URL=$(gcloud run services describe "$SERVICE_NAME" --region "$REGION" --project "$PROJECT_ID" --format 'value(status.url)')

echo "⏰ Configurazione Cloud Scheduler (sincronizzazione ogni 3 minuti nel Free Tier)..."
gcloud scheduler jobs create http "${SERVICE_NAME}-sync" \
  --schedule="*/3 * * * *" \
  --uri="${SERVICE_URL}/sync" \
  --http-method=POST \
  --location="$REGION" \
  --project="$PROJECT_ID" \
  --oidc-service-account-email="$(gcloud config get-value account 2>/dev/null || true)" \
  --description="Sincronizzazione incrementale Gmail ogni 3 minuti" \
  || gcloud scheduler jobs update http "${SERVICE_NAME}-sync" \
  --schedule="*/3 * * * *" \
  --uri="${SERVICE_URL}/sync" \
  --http-method=POST \
  --location="$REGION" \
  --project="$PROJECT_ID" \
  --oidc-service-account-email="$(gcloud config get-value account 2>/dev/null || true)"

echo "⏰ Configurazione Cloud Scheduler (briefing mattutino ore 08:00 Europe/Rome)..."
gcloud scheduler jobs create http "${SERVICE_NAME}-morning-briefing" \
  --schedule="0 8 * * *" \
  --time-zone="Europe/Rome" \
  --uri="${SERVICE_URL}/digest?type=morning" \
  --http-method=POST \
  --location="$REGION" \
  --project="$PROJECT_ID" \
  --oidc-service-account-email="$(gcloud config get-value account 2>/dev/null || true)" \
  --description="Briefing mattutino posta elettronica ore 08:00" \
  || gcloud scheduler jobs update http "${SERVICE_NAME}-morning-briefing" \
  --schedule="0 8 * * *" \
  --time-zone="Europe/Rome" \
  --uri="${SERVICE_URL}/digest?type=morning" \
  --http-method=POST \
  --location="$REGION" \
  --project="$PROJECT_ID" \
  --oidc-service-account-email="$(gcloud config get-value account 2>/dev/null || true)"

echo "⏰ Configurazione Cloud Scheduler (report serale ore 20:00 Europe/Rome)..."
gcloud scheduler jobs create http "${SERVICE_NAME}-evening-report" \
  --schedule="0 20 * * *" \
  --time-zone="Europe/Rome" \
  --uri="${SERVICE_URL}/digest?type=evening" \
  --http-method=POST \
  --location="$REGION" \
  --project="$PROJECT_ID" \
  --oidc-service-account-email="$(gcloud config get-value account 2>/dev/null || true)" \
  --description="Riepilogo serale posta elettronica ore 20:00" \
  || gcloud scheduler jobs update http "${SERVICE_NAME}-evening-report" \
  --schedule="0 20 * * *" \
  --time-zone="Europe/Rome" \
  --uri="${SERVICE_URL}/digest?type=evening" \
  --http-method=POST \
  --location="$REGION" \
  --project="$PROJECT_ID" \
  --oidc-service-account-email="$(gcloud config get-value account 2>/dev/null || true)"

echo "🎉 Configurazione Cloud Run + Cloud Scheduler completata al 100% nel Free Tier!"

