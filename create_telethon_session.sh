#!/bin/sh
# Run inside the Fly instance or local container to create Telethon session interactively.
python - <<'PY'
from telethon import TelegramClient
import os
api_id = int(os.environ.get('TELEGRAM_API_ID') or 0)
api_hash = os.environ.get('TELEGRAM_API_HASH')
print('Starting Telethon interactive session creation...')
TelegramClient('/data/merchant_session', api_id, api_hash).start()
print('Session created at /data/merchant_session')
PY
