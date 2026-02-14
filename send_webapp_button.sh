#!/usr/bin/env bash
set -euo pipefail

# Usage: ./scripts/send_webapp_button.sh [PUBLIC_URL]
# Reads TELEGRAM_BOT_TOKEN from .env, finds a chat that started the bot, and sends a message
# with an inline keyboard that opens the provided PUBLIC_URL as a Telegram Web App.

cd "$(dirname "$0")/.."

# load .env (simple parser)
if [ -f .env ]; then
  export $(grep -v '^#' .env | xargs)
fi

if [ -z "${TELEGRAM_BOT_TOKEN:-}" ]; then
  echo "ERROR: TELEGRAM_BOT_TOKEN is not set in .env"
  exit 1
fi

URL=${1:-}
if [ -z "$URL" ]; then
  # try to detect localtunnel URL
  URL=$(grep -oE 'https?://[a-zA-Z0-9._-]+\.loca\.lt' logs/termux-tunnel.log | head -n1 || true)
fi
if [ -z "$URL" ]; then
  echo "Provide PUBLIC_URL as an argument or start localtunnel so the URL is available in logs/termux-tunnel.log"
  echo "Usage: $0 https://your-subdomain.loca.lt"
  exit 1
fi

# get last chat id that interacted with the bot
UPDATES=$(curl -s "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/getUpdates")
CHAT_ID=$(echo "$UPDATES" | grep -oP '"chat":\{"id":\K-?\d+' | head -n1 || true)
if [ -z "$CHAT_ID" ]; then
  echo "No chat_id found in bot updates. Open a chat with your bot in Telegram and send /start, then re-run this script."
  exit 1
fi

REPLY=$(cat <<JSON
{"inline_keyboard":[[{"text":"Открыть магазин","web_app":{"url":"$URL"}}]]}
JSON
)

curl -s -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
  -d chat_id="$CHAT_ID" \
  -d text="Открыть магазин" \
  -d "reply_markup=$REPLY"

echo "WebApp button sent to chat $CHAT_ID → $URL"