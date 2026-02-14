import os
import re
import uuid
import asyncio
from typing import Optional
from fastapi import FastAPI, BackgroundTasks, Request, HTTPException, Depends, Header
from fastapi.responses import JSONResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from telethon import TelegramClient, events
from dotenv import load_dotenv
import sqlite3
import json
import threading
from datetime import datetime

load_dotenv()

API_ID = int(os.getenv('TELEGRAM_API_ID', '0'))
API_HASH = os.getenv('TELEGRAM_API_HASH', '')
SESSION = os.getenv('TELEGRAM_SESSION', 'merchant_session')  # path for Telethon session
CRYPTOBOT = os.getenv('CRYPTOBOT_USERNAME', 'send')  # @send (CryptoBot) by default
INVOICE_TEMPLATE = os.getenv('INVOICE_TEMPLATE', 'create_invoice {amount} {currency} {comment} {buyer}')
# conversion rate and button fallback options
RUB_TO_USD_RATE = float(os.getenv('RUB_TO_USD_RATE', '0.0125'))  # default ~0.0125 USD per 1 RUB
INVOICE_BUTTON_FALLBACK = os.getenv('INVOICE_BUTTON_FALLBACK', 'false').lower() in ('1','true','yes')

# Admin / session configuration
ADMIN_KEY = os.getenv('ADMIN_KEY', '')
ADMIN_USERNAME = os.getenv('ADMIN_USERNAME', 'admin')
ADMIN_PASSWORD = os.getenv('ADMIN_PASSWORD', 'changeme')
SECRET_KEY = os.getenv('SECRET_KEY') or os.urandom(32).hex()
# set COOKIE_SECURE=true in production (requires HTTPS) to restrict cookies to secure transport
COOKIE_SECURE = os.getenv('COOKIE_SECURE', 'false').lower() in ('1','true','yes')

# Telegram Bot token (optional) used to validate Telegram Login Widget / WebApp initData
TELEGRAM_BOT_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN', '')

# Optional preview password to gate the public storefront (useful for temporary tunnels).
# If set, non-Telegram browsers must POST to /preview_auth with the password to set a short-lived preview_session cookie.
PREVIEW_PASSWORD = os.getenv('PREVIEW_PASSWORD', '')

if not API_ID or not API_HASH:
    print('WARNING: TELEGRAM_API_ID / TELEGRAM_API_HASH are not set — Telethon will fail until you provide them.')

app = FastAPI(title='Single-item shop (Telegram WebApp + CryptoBot adapter)')
app.mount('/static', StaticFiles(directory=os.path.abspath(os.path.join(os.path.dirname(__file__), '../frontend'))), name='static')

# Better validation logging: return clear 422 body + log raw request for debugging
from fastapi.exceptions import RequestValidationError

@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    try:
        raw = (await request.body()).decode('utf-8')
    except Exception:
        raw = '<could not read request body>'
    print('RequestValidationError on', request.url.path, 'body=', raw, 'errors=', exc.errors())
    return JSONResponse(status_code=422, content={
        'error': 'validation_error',
        'details': exc.errors(),
        'body': raw
    })

# persistent orders (SQLite)
DB_PATH = os.path.join(os.path.dirname(__file__), 'orders.db')

def init_db(path=DB_PATH):
    # increase timeout and enable WAL to reduce "database is locked" errors when
    # multiple processes/threads occasionally access SQLite concurrently.
    conn = sqlite3.connect(path, check_same_thread=False, timeout=30.0)
    # enable WAL mode and a reasonable busy timeout
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=30000;")
    except Exception:
        pass

    conn.execute('''
        CREATE TABLE IF NOT EXISTS orders (
            id TEXT PRIMARY KEY,
            buyer_id INTEGER,
            buyer_username TEXT,
            amount INTEGER,
            currency TEXT,
            product TEXT,
            comment TEXT,
            status TEXT,
            invoice_text TEXT,
            invoice_url TEXT,
            error TEXT
        )
    ''')
    conn.commit()

    # backfill schema for existing DBs: add invoice_text column if missing
    try:
        cols = [c[1] for c in conn.execute("PRAGMA table_info('orders')").fetchall()]
        if 'invoice_text' not in cols:
            conn.execute("ALTER TABLE orders ADD COLUMN invoice_text TEXT")
            conn.commit()
    except Exception:
        pass

    return conn

# single global DB connection for this small demo
_conn = init_db()

class DBWrapper:
    """Light wrapper around sqlite3.Connection that retries on temporary
    "database is locked" OperationalError. Keeping retries low and short
    delays so the app is still responsive but more robust under reloads.
    """
    def __init__(self, conn, retries: int = 8, delay: float = 0.1):
        self._conn = conn
        self._retries = retries
        self._delay = delay

    def execute(self, *args, **kwargs):
        import sqlite3, time
        attempts = self._retries
        while True:
            try:
                return self._conn.execute(*args, **kwargs)
            except sqlite3.OperationalError as e:
                if "locked" in str(e).lower() and attempts > 0:
                    attempts -= 1
                    time.sleep(self._delay)
                    continue
                raise

    def commit(self):
        return self._conn.commit()

    def cursor(self):
        return self._conn.cursor()

    def close(self):
        return self._conn.close()

# expose a DB-like object for the rest of the code
db = DBWrapper(_conn)

async def _wait_for_session_unlocked(session_name: str, max_wait: int = 60) -> bool:
    """Return True when the Telethon session sqlite file becomes available
    for exclusive access (or doesn't exist). Polls until max_wait seconds.
    """
    import time, sqlite3
    path = session_name if session_name.endswith('.session') else session_name + '.session'
    if not os.path.exists(path):
        return True
    deadline = time.time() + float(max_wait)
    while time.time() < deadline:
        try:
            conn = sqlite3.connect(path, timeout=1.0)
            conn.execute("SELECT name FROM sqlite_master LIMIT 1;")
            conn.close()
            return True
        except sqlite3.OperationalError as e:
            if 'locked' in str(e).lower():
                await asyncio.sleep(1.0)
                continue
            return False
        except Exception:
            return False
    return False

# lock protecting writes to invoices.log from concurrent async callbacks in this process
invoice_log_lock = threading.Lock()

# ----------------------- simple signed-cookie sessions -----------------------
import base64, hashlib, hmac, time, secrets

def _sign_session(payload: dict) -> str:
    s = json.dumps(payload, separators=(',', ':'), sort_keys=True)
    sig = hmac.new(SECRET_KEY.encode(), s.encode(), hashlib.sha256).hexdigest()
    b = base64.urlsafe_b64encode(s.encode()).decode().rstrip('=')
    return f"{b}.{sig}"

def _unsign_session(value: str) -> Optional[dict]:
    try:
        data_b64, sig = value.rsplit('.', 1)
        padded = data_b64 + '=' * (-len(data_b64) % 4)
        s = base64.urlsafe_b64decode(padded.encode()).decode()
        expected = hmac.new(SECRET_KEY.encode(), s.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, sig):
            return None
        payload = json.loads(s)
        if payload.get('exp') and time.time() > payload['exp']:
            return None
        return payload
    except Exception:
        return None

def make_session_cookie(data: dict, max_age: int = 7 * 24 * 3600) -> tuple[str, int]:
    payload = data.copy()
    payload['exp'] = int(time.time()) + int(max_age)
    return _sign_session(payload), payload['exp']

# helper to read cookie from request (returns dict or None)
def get_session_from_request(request, cookie_name='admin_session'):
    raw = request.cookies.get(cookie_name)
    if not raw:
        return None
    return _unsign_session(raw)

# ----------------------- Telegram Login verification -----------------------

def verify_telegram_auth(data: dict) -> bool:
    """Verify Telegram Login widget data per Telegram docs using bot token.
    Expects `data` to contain 'hash'. Returns True if signature valid.
    """
    if not TELEGRAM_BOT_TOKEN:
        return False
    hash_received = data.get('hash')
    if not hash_received:
        return False
    # build data_check_string
    fields = []
    for k, v in data.items():
        if k == 'hash':
            continue
        fields.append(f"{k}={v}")
    fields.sort()
    data_check_string = '\n'.join(fields)
    secret_key = hashlib.sha256(TELEGRAM_BOT_TOKEN.encode()).digest()
    computed = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(computed, hash_received)


client: Optional[TelegramClient] = None

# helper DB functions
def db_get_order(order_id: str):
    cur = db.execute('SELECT id,buyer_id,buyer_username,amount,currency,product,comment,status,invoice_text,invoice_url,error FROM orders WHERE id=?', (order_id,))
    row = cur.fetchone()
    if not row:
        return None
    keys = ['id','buyer_id','buyer_username','amount','currency','product','comment','status','invoice_text','invoice_url','error']
    return dict(zip(keys, row))

def db_list_orders():
    cur = db.execute('SELECT id,buyer_id,buyer_username,amount,currency,product,comment,status,invoice_text,invoice_url,error FROM orders')
    keys = ['id','buyer_id','buyer_username','amount','currency','product','comment','status','invoice_text','invoice_url','error']
    return [dict(zip(keys, r)) for r in cur.fetchall()]


async def require_admin(request: Request, x_admin_key: Optional[str] = Header(None), authorization: Optional[str] = Header(None)):
    """Admin check for endpoints. Accepts either API key (x-admin-key / Authorization) OR a valid signed admin_session cookie."""
    # 1) header-based API key (backwards compatible)
    key = x_admin_key
    if not key and authorization and authorization.lower().startswith('bearer '):
        key = authorization.split(' ', 1)[1]
    if ADMIN_KEY and key and key == ADMIN_KEY:
        return True

    # 2) cookie-based session
    sess = get_session_from_request(request, cookie_name='admin_session')
    if sess and sess.get('user') == ADMIN_USERNAME and sess.get('role') == 'admin':
        return True

    raise HTTPException(status_code=401, detail='unauthorized')


class CreateInvoiceRequest(BaseModel):
    # Optional fields must have a default None with Pydantic v2 to be truly optional
    buyer_id: Optional[int] = None
    buyer_username: Optional[str] = None
    amount: int
    currency: str
    product: str
    comment: Optional[str] = None

    def validate_either_buyer(self):
        # allow missing buyer info (frontend may prompt username), but log if both absent
        if not (self.buyer_id or self.buyer_username):
            print('Warning: invoice created without buyer_id/buyer_username')
            return True
        return True


class LoginRequest(BaseModel):
    username: str
    password: str


class TgInitData(BaseModel):
    # accept either the raw initData string or the parsed fields
    initData: Optional[str] = None
    data: Optional[dict] = None


@app.on_event('startup')
async def startup_event():
    """Start Telethon if possible. If startup fails (sqlite locked etc.), log and
    spawn a background reconnect loop so the FastAPI app still comes up.
    """
    global client
    client = TelegramClient(SESSION, API_ID, API_HASH)
    try:
        # brief probe: wait a few seconds if the Telethon session sqlite file is locked
        try:
            ok = await _wait_for_session_unlocked(SESSION, max_wait=5)
        except Exception:
            ok = True
        if not ok:
            raise RuntimeError('Telethon session file locked on startup')

        await client.start()
        print('Telethon client started; logged in as', await client.get_me())

        # background listener for paid confirmations (only register when client started)
        @client.on(events.NewMessage(chats=CRYPTOBOT))
        async def cryptobot_listener(event):
            text = (event.message.message or '').lower()
            # naive "paid" detection — adapt to CryptoBot language
            if 'paid' in text or 'оплачен' in text:
                # try to find invoice url / id
                urls = re.findall(r'https?://\S+', event.message.message or '')
                # mark orders that have this url
                cur = db.execute('SELECT id,invoice_url,status FROM orders WHERE invoice_url IS NOT NULL')
                rows = cur.fetchall()
                for oid, inv_url, st in rows:
                    if inv_url and inv_url in (urls or []) and st != 'paid':
                        db.execute('UPDATE orders SET status=? WHERE id=?', ('paid', oid))
                        db.commit()
                        print('Order', oid, 'marked as paid (detected from CryptoBot)')
                        # try to notify buyer in Telegram (best-effort)
                        try:
                            cur2 = db.execute('SELECT buyer_id,buyer_username,product,amount,currency,invoice_text FROM orders WHERE id=?', (oid,))
                            brow = cur2.fetchone()
                            if brow:
                                b_id, b_un, prod, amt, curc, itext = brow
                                target = b_id or b_un
                                if target and client and client.is_connected():
                                    text_to_send = itext or f"Счёт оплачен: {inv_url}\nТовар: {prod} — {amt} {curc}"
                                    try:
                                        await client.send_message(target, f"Платёж получен — спасибо!\n{text_to_send}")
                                    except Exception:
                                        pass
                        except Exception:
                            pass

    except Exception as exc:
        print('WARNING: Telethon failed to start on startup:', repr(exc))
        client = None

        # background reconnect attempts (non-blocking) with session-lock awareness
        async def _reconnect_loop():
            global client
            delay = 5
            attempt = 0
            while True:
                attempt += 1
                print(f'Telethon reconnect attempt {attempt}...')

                # wait briefly for the Telethon session file to become available
                try:
                    ok = await _wait_for_session_unlocked(SESSION, max_wait=30)
                    if not ok:
                        print('Telethon session file still locked (wait timed out); will retry.')
                        await asyncio.sleep(delay)
                        delay = min(delay * 2, 60)
                        continue
                except Exception:
                    # best-effort only
                    pass

                try:
                    tmp = TelegramClient(SESSION, API_ID, API_HASH)
                    await tmp.start()
                    # attach handler after successful start
                    client = tmp
                    print('Telethon reconnected; logged in as', await client.get_me())

                    @client.on(events.NewMessage(chats=CRYPTOBOT))
                    async def cryptobot_listener(event):
                        text = (event.message.message or '').lower()
                        if 'paid' in text or 'оплачен' in text:
                            urls = re.findall(r'https?://\S+', event.message.message or '')
                            cur = db.execute('SELECT id,invoice_url,status FROM orders WHERE invoice_url IS NOT NULL')
                            rows = cur.fetchall()
                            for oid, inv_url, st in rows:
                                if inv_url and inv_url in (urls or []) and st != 'paid':
                                    db.execute('UPDATE orders SET status=? WHERE id=?', ('paid', oid))
                                    db.commit()
                                    print('Order', oid, 'marked as paid (detected from CryptoBot)')
                                    # try to notify buyer in Telegram (best-effort)
                                    try:
                                        cur2 = db.execute('SELECT buyer_id,buyer_username,product,amount,currency,invoice_text FROM orders WHERE id=?', (oid,))
                                        brow = cur2.fetchone()
                                        if brow:
                                            b_id, b_un, prod, amt, curc, itext = brow
                                            target = b_id or b_un
                                            if target and client and client.is_connected():
                                                text_to_send = itext or f"Счёт оплачен: {inv_url}\nТовар: {prod} — {amt} {curc}"
                                                try:
                                                    await client.send_message(target, f"Платёж получен — спасибо!\n{text_to_send}")
                                                except Exception:
                                                    pass
                                    except Exception:
                                        pass
                    return

                except Exception as e:
                    # if the session DB is locked, increase backoff and retry (common on Windows/dev)
                    msg = str(e).lower()
                    if 'database is locked' in msg or 'locked' in msg:
                        print('Reconnect failed (session DB locked):', repr(e))
                        await asyncio.sleep(delay)
                        delay = min(delay * 2, 60)
                        continue

                    print('Reconnect failed:', repr(e))
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 60)
                    continue

        # start background reconnect task but don't await it
        asyncio.create_task(_reconnect_loop())

@app.on_event('shutdown')
async def shutdown_event():
    global client
    if client:
        await client.disconnect()

@app.get('/')
async def root():
    # serve frontend index
    return FileResponse(os.path.abspath(os.path.join(os.path.dirname(__file__), '../frontend/index.html')))

@app.post('/create_invoice')
async def create_invoice(req: CreateInvoiceRequest, background: BackgroundTasks, request: Request):
    # allow buyer session from cookie (set by Telegram WebApp login) when frontend didn't supply buyer_id
    sess = get_session_from_request(request, cookie_name='buyer_session')
    if sess:
        try:
            if not req.buyer_id and sess.get('id'):
                req.buyer_id = int(sess.get('id'))
            if not req.buyer_username and sess.get('username'):
                req.buyer_username = sess.get('username')
        except Exception:
            pass

    if client is None or not client.is_connected():
        raise HTTPException(status_code=500, detail='Telegram client not initialized')

    order_id = str(uuid.uuid4())
    comment = req.comment or f'Order {order_id} — {req.product}'
    db.execute('INSERT INTO orders (id,buyer_id,buyer_username,amount,currency,product,comment,status) VALUES (?,?,?,?,?,?,?,?)',
               (order_id, req.buyer_id, req.buyer_username, req.amount, req.currency, req.product, comment, 'pending'))
    db.commit()

    # build command for CryptoBot — allow template variables
    buyer_token = req.buyer_username or (str(req.buyer_id) if req.buyer_id else '')
    command = INVOICE_TEMPLATE.format(amount=req.amount, currency=req.currency, comment=comment, buyer=buyer_token)

    # helper: automate button clicks and send amount (best-effort)
    async def _automate_buttons_and_amount():
        try:
            seq_raw = os.getenv('INVOICE_BUTTON_SEQUENCE', 'Создать счёт|Одноразовый|Далее')
            seq = [s.strip() for s in seq_raw.split('|') if s.strip()]
            latest = (await client.get_messages(CRYPTOBOT, limit=1))[0]
            if latest and getattr(latest, 'buttons', None):
                cur_msg = latest
                for label in seq:
                    alternatives = [a.strip() for a in label.split('/') if a.strip()]
                    matched = False
                    for r, row in enumerate(cur_msg.buttons):
                        for c, btn in enumerate(row):
                            text = (getattr(btn, 'text', '') or str(btn) or '').strip()
                            if not text:
                                continue
                            nt = text.lower()
                            for alt in alternatives:
                                alt_n = alt.lower()
                                if nt == alt_n or nt.startswith(alt_n) or alt_n in nt:
                                    try:
                                        await cur_msg.click(r, c)
                                        await asyncio.sleep(0.7)
                                        cur_msg = (await client.get_messages(CRYPTOBOT, limit=1))[0]
                                        matched = True
                                        break
                                    except Exception:
                                        pass
                            if matched:
                                break
                        if matched:
                            break
                    if not matched and INVOICE_BUTTON_FALLBACK:
                        try:
                            await cur_msg.click(0, 0)
                            await asyncio.sleep(0.7)
                            cur_msg = (await client.get_messages(CRYPTOBOT, limit=1))[0]
                        except Exception:
                            pass
            # decide whether to send amount
            latest = (await client.get_messages(CRYPTOBOT, limit=1))[0]
            prompt = (latest.message or '').lower() if latest else ''
            amount_sent = False
            if any(x in prompt for x in ['введите', 'количество', 'amount', 'sum', 'сумма']):
                send_amount = req.amount
                send_currency = req.currency
                if req.currency and req.currency.upper() == 'RUB':
                    send_amount = round(req.amount * RUB_TO_USD_RATE, 2)
                    send_currency = 'USD'
                await client.send_message(CRYPTOBOT, f"{send_amount} {send_currency}")
                amount_sent = True
                await asyncio.sleep(0.7)
            if not amount_sent:
                try:
                    send_amount = req.amount
                    send_currency = req.currency
                    if req.currency and req.currency.upper() == 'RUB':
                        send_amount = round(req.amount * RUB_TO_USD_RATE, 2)
                        send_currency = 'USD'
                    await client.send_message(CRYPTOBOT, f"{send_amount} {send_currency}", reply_to=latest.id if latest else None)
                    await asyncio.sleep(0.7)
                except Exception:
                    pass
        except Exception:
            pass

    # main worker (background fallback) - keeps previous behavior
    async def do_work():
        try:
            # if synchronous path already sent the command, don't resend
            cur = db.execute('SELECT status, invoice_url FROM orders WHERE id=?', (order_id,))
            row = cur.fetchone()
            status_now = row[0] if row else None
            if status_now == 'command_sent':
                # synchronous path already sent the command and ran automation — skip re-running it here
                sent = None
            else:
                sent = await client.send_message(CRYPTOBOT, command)
                # only run button/amount automation when we actually sent the command in this worker
                await _automate_buttons_and_amount()

            # wait (long) for any message that contains an invoice link (http or t.me)
            @client.on(events.NewMessage(chats=CRYPTOBOT))
            async def _waiter(ev):
                txt = ev.message.message or ''
                # only proceed if this message looks relevant (comment prefix, amount, or any link)
                if comment.split()[0] in txt or str(req.amount) in txt or re.search(r'https?://\S+|t\.me/\S+', txt):
                    # attempt to extract a URL and prefer the whole invoice message when present
                    invoice_url = None
                    invoice_text = None
                    db_success = False

                    # look for explicit "Скопируйте ссылку..." block first
                    m = re.search(r'(Скопируйте ссылку, чтобы поделиться сч[ёе]том:\s*)(?:\r?\n)?(https?://\S+|t\.me/\S+)', txt, re.IGNORECASE)
                    if m:
                        invoice_url = m.group(2).strip()
                        invoice_text = txt.strip() if re.search(r'\bСч[eе]т\b', txt, re.IGNORECASE) else (m.group(1).strip() + '\n' + m.group(2).strip())
                    else:
                        found = re.search(r'(https?://\S+|t\.me/\S+)', txt)
                        if found:
                            invoice_url = found.group(0)
                            invoice_text = txt.strip() if re.search(r'\bСч[eе]т\b', txt, re.IGNORECASE) else found.group(0)

                    if invoice_url:
                        if invoice_url.startswith('t.me/'):
                            invoice_url = 'https://' + invoice_url
                        try:
                            db.execute('UPDATE orders SET invoice_url=?, invoice_text=?, status=? WHERE id=?', (invoice_url, invoice_text, 'sent', order_id))
                            db.commit()
                            db_success = True
                        except Exception:
                            db_success = False

                        # forward + summary + payment options (reuse existing logic)
                        usd_amount = None
                        try:
                            if req.currency and req.currency.upper() == 'RUB':
                                usd_amount = round(req.amount * RUB_TO_USD_RATE, 2)
                        except Exception:
                            usd_amount = None
                        target = req.buyer_id or req.buyer_username
                        if target:
                            try:
                                amount_line = f"{req.amount} {req.currency}"
                                if usd_amount is not None:
                                    amount_line += f" (≈ {usd_amount} USD)"
                                display = invoice_text or invoice_url
                                await client.send_message(target, f"Вам выставлен счёт:\n{display}\n\nТовар: {req.product} — {amount_line}")
                            except Exception:
                                pass
                        try:
                            summary_lines = [f"Счёт создан — {req.product} — {req.amount} {req.currency}"]
                            if usd_amount is not None:
                                summary_lines.append(f"Сумма в USD: {usd_amount}")
                            summary_lines.append(f"Ссылка покупателю: {invoice_url}")
                            await client.send_message('me', "\n".join(summary_lines))
                        except Exception:
                            pass

                    # log the waiter event to invoices.log (append-only). Include timestamp, order_id,
                    # matched invoice_url (or 'none'), full message text, and whether DB update succeeded.
                    try:
                        log_path = os.path.join(os.path.dirname(__file__), 'invoices.log')
                        log_entry = {
                            'ts': datetime.utcnow().isoformat() + 'Z',
                            'order_id': order_id,
                            'matched_invoice_url': invoice_url if invoice_url else 'none',
                            'invoice_text': invoice_text if invoice_text else None,
                            'message_text': txt,
                            'db_updated': bool(db_success)
                        }
                        # protect concurrent writes within this process
                        with invoice_log_lock:
                            with open(log_path, 'a', encoding='utf-8') as lf:
                                lf.write(json.dumps(log_entry, ensure_ascii=False) + '\n')
                    except Exception:
                        # don't let logging errors crash the bot - best-effort only
                        pass
                        client.remove_event_handler(_waiter)

            # wait a short time then mark waiting if nothing
            await asyncio.sleep(30)
            cur = db.execute('SELECT invoice_url FROM orders WHERE id=?', (order_id,))
            row = cur.fetchone()
            inv = row[0] if row else None
            if not inv:
                db.execute('UPDATE orders SET status=? WHERE id=?', ('waiting_for_invoice', order_id))
                db.commit()
        except Exception as e:
            db.execute('UPDATE orders SET status=?, error=? WHERE id=?', ('error', str(e), order_id))
            db.commit()

    # synchronous short attempt: try to get invoice immediately so frontend can show link
    try:
        # mark that we've already sent the command for this order so background won't resend
        db.execute('UPDATE orders SET status=? WHERE id=?', ('command_sent', order_id))
        db.commit()

        await client.send_message(CRYPTOBOT, command)
        await _automate_buttons_and_amount()
        try:
            ev = await client.wait_for(events.NewMessage(chats=CRYPTOBOT), timeout=20, predicate=lambda e: (
                (comment.split()[0] in (e.message.message or '')) or
                (str(req.amount) in (e.message.message or '')) or
                (re.search(r'https?://\S+|t\.me/\S+', (e.message.message or '')))
            ))
            txt = ev.message.message or ''

            # capture the URL and prefer the full invoice block when present (contains "Счёт")
            invoice_url = None
            invoice_text = None

            # explicit "Скопируйте ссылку..." + link -> prefer full message if it also contains 'Счёт'
            m = re.search(r'(Скопируйте ссылку, чтобы поделиться сч[ёе]том:\s*)(?:\r?\n)?(https?://\S+|t\.me/\S+)', txt, re.IGNORECASE)
            if m:
                invoice_url = m.group(2).strip()
                if re.search(r'\bСч[eе]т\b', txt, re.IGNORECASE):
                    invoice_text = txt.strip()   # include the "Счёт #..." line as well
                else:
                    invoice_text = m.group(1).strip() + '\n' + m.group(2).strip()
            else:
                # fallback: any URL present
                found = re.search(r'(https?://\S+|t\.me/\S+)', txt)
                if found:
                    invoice_url = found.group(0)
                    if re.search(r'\bСч[eе]т\b', txt, re.IGNORECASE):
                        invoice_text = txt.strip()
                    else:
                        invoice_text = found.group(0)

            if invoice_url:
                if invoice_url.startswith('t.me/'):
                    invoice_url = 'https://' + invoice_url
                db.execute('UPDATE orders SET invoice_url=?, invoice_text=?, status=? WHERE id=?', (invoice_url, invoice_text, 'sent', order_id))
                db.commit()
                usd_amount = None
                target = req.buyer_id or req.buyer_username
                if target:
                    try:
                        amount_line = f"{req.amount} {req.currency}"
                        if usd_amount is not None:
                            amount_line += f" (≈ {usd_amount} USD)"
                        display = invoice_text or invoice_url
                        await client.send_message(target, f"Вам выставлен счёт:\n{display}\n\nТовар: {req.product} — {amount_line}")
                    except Exception:
                        pass
                try:
                    summary_lines = [f"Счёт создан — {req.product} — {req.amount} {req.currency}"]
                    if usd_amount is not None:
                        summary_lines.append(f"Сумма в USD: {usd_amount}")
                    summary_lines.append(f"Ссылка покупателю: {invoice_url}")
                    await client.send_message('me', "\n".join(summary_lines))
                except Exception:
                    pass
                try:
                    payment_opts = os.getenv('PAYMENT_OPTIONS', 'USDT, BTC, ETH, USDC')
                    # send payment options only to merchant ('me'); do NOT send to buyer
                    try:
                        sent_opts = await client.send_message('me', f"Способы оплаты: {payment_opts}\n(ответом будет указана сумма в USD)")
                        if usd_amount is not None:
                            await client.send_message('me', f"Сумма в USD: {usd_amount}", reply_to=sent_opts.id)
                    except Exception:
                        pass
                except Exception:
                    pass
        except Exception:
            # no immediate invoice — schedule background worker
            background.add_task(do_work)
    except Exception:
        # if sending command fails, schedule background worker nonetheless
        background.add_task(do_work)

    o = db_get_order(order_id)
    return JSONResponse({'order_id': order_id, 'status': o['status'] if o else 'unknown', 'invoice_url': o.get('invoice_url') if o else None, 'invoice_text': o.get('invoice_text') if o else None})

@app.get('/order/{order_id}')
async def get_order(order_id: str):
    o = db_get_order(order_id)
    if not o:
        raise HTTPException(status_code=404, detail='Order not found')

    # If invoice_text is missing but invoice_url exists, try to recover full message
    try:
        if (not o.get('invoice_text')) and o.get('invoice_url') and client and client.is_connected():
            # search recent messages from CryptoBot for a message containing the URL
            msgs = await client.get_messages(CRYPTOBOT, limit=40)
            found_text = None
            for m in msgs:
                txt = (m.message or '').strip()
                if not txt:
                    continue
                if o['invoice_url'] in txt or o['invoice_url'].replace('https://','') in txt:
                    found_text = txt
                    break
            if found_text:
                db.execute('UPDATE orders SET invoice_text=? WHERE id=?', (found_text, order_id))
                db.commit()
                o = db_get_order(order_id)
    except Exception:
        # best-effort only — don't fail the request
        pass

    # Recovery pass: if order not yet marked 'sent', scan recent CryptoBot messages for a matching invoice
    try:
        if o.get('status') != 'sent' and client and client.is_connected():
            msgs = await client.get_messages(CRYPTOBOT, limit=100)
            for m in msgs:
                txt = (m.message or '')
                if not txt:
                    continue
                # look for invoice link or the explicit phrase
                if 'Скопируйте ссылку' in txt or re.search(r't\.me/send\?start=|https?://t\.me/send\?start=', txt):
                    found = re.search(r'(https?://\S+|t\.me/\S+)', txt)
                    if not found:
                        continue
                    candidate_url = found.group(0)
                    # match by amount, currency-converted USD, comment prefix or buyer username
                    try:
                        amt_match = str(o.get('amount')) in txt
                    except Exception:
                        amt_match = False
                    usd_amt = None
                    try:
                        if o.get('currency') and o['currency'].upper() == 'RUB':
                            usd_amt = round(o['amount'] * RUB_TO_USD_RATE, 2)
                    except Exception:
                        usd_amt = None
                    usd_match = (usd_amt is not None) and (str(usd_amt) in txt)
                    comment_prefix = (o.get('comment') or '').split()[0]
                    comment_match = comment_prefix and comment_prefix in txt
                    buyer_match = o.get('buyer_username') and (o['buyer_username'] in txt)

                    if amt_match or usd_match or comment_match or buyer_match:
                        invoice_text = txt.strip()
                        invoice_url = candidate_url if not candidate_url.startswith('t.me/') else 'https://' + candidate_url
                        db.execute('UPDATE orders SET invoice_url=?, invoice_text=?, status=? WHERE id=?', (invoice_url, invoice_text, 'sent', order_id))
                        db.commit()
                        # forward to buyer if present
                        target = o.get('buyer_id') or o.get('buyer_username')
                        if target:
                            try:
                                await client.send_message(target, f"Вам выставлен счёт:\n{invoice_text}\n\nТовар: {o.get('product')} — {o.get('amount')} {o.get('currency')}")
                            except Exception:
                                pass
                        o = db_get_order(order_id)
                        break
    except Exception:
        pass

    return o

@app.get('/user/{identifier}/orders')
async def user_orders(identifier: str):
    """Return orders for a buyer identifier (numeric buyer_id or buyer_username)."""
    keys = ['id','buyer_id','buyer_username','amount','currency','product','comment','status','invoice_text','invoice_url','error']
    try:
        if identifier.isdigit():
            cur = db.execute('SELECT id,buyer_id,buyer_username,amount,currency,product,comment,status,invoice_text,invoice_url,error FROM orders WHERE buyer_id=?', (int(identifier),))
        else:
            uname = identifier.lstrip('@')
            cur = db.execute('SELECT id,buyer_id,buyer_username,amount,currency,product,comment,status,invoice_text,invoice_url,error FROM orders WHERE buyer_username=?', (uname,))
        rows = cur.fetchall()
        return [dict(zip(keys, r)) for r in rows]
    except Exception:
        raise HTTPException(status_code=500, detail='DB error')


@app.delete('/user/{identifier}', dependencies=[Depends(require_admin)])
async def delete_user_orders(identifier: str):
    """GDPR: delete all orders for a buyer identifier (admin only)."""
    try:
        if identifier.isdigit():
            db.execute('DELETE FROM orders WHERE buyer_id=?', (int(identifier),))
        else:
            db.execute('DELETE FROM orders WHERE buyer_username=?', (identifier.lstrip('@'),))
        db.commit()
        return {'ok': True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# (Depends, Header already imported at top)


# admin auth helper (defined earlier in file)

@app.get('/admin/orders', dependencies=[Depends(require_admin)])
async def admin_orders():
    # simple JSON admin endpoint (for demo)
    return db_list_orders()


@app.get('/admin/status')
async def admin_status():
    # return basic runtime status for monitoring
    try:
        db.execute('SELECT 1')
        db_ok = True
    except Exception:
        db_ok = False
    return {
        'telethon_connected': bool(client and client.is_connected()),
        'db_accessible': db_ok,
        'session_file': SESSION
    }


@app.post('/auth/login')
async def auth_login(creds: LoginRequest, response: JSONResponse):
    # simple admin username/password -> signed cookie session
    ok_user = hmac.compare_digest(creds.username or '', ADMIN_USERNAME or '')
    ok_pass = hmac.compare_digest(creds.password or '', ADMIN_PASSWORD or '')
    if not (ok_user and ok_pass):
        raise HTTPException(status_code=401, detail='invalid credentials')
    cookie_value, exp = make_session_cookie({'user': ADMIN_USERNAME, 'role': 'admin'})
    resp = JSONResponse({'ok': True, 'expires': exp})
    # set Secure flag according to COOKIE_SECURE environment variable (set to true in production)
    resp.set_cookie('admin_session', cookie_value, httponly=True, samesite='lax', secure=COOKIE_SECURE, path='/')
    return resp


@app.post('/auth/logout')
async def auth_logout(response: JSONResponse):
    resp = JSONResponse({'ok': True})
    resp.delete_cookie('admin_session', path='/')
    resp.delete_cookie('buyer_session', path='/')
    return resp


@app.get('/auth/me')
async def auth_me(request: Request):
    # return any recognized sessions (admin / buyer)
    admin_sess = get_session_from_request(request, cookie_name='admin_session')
    buyer_sess = get_session_from_request(request, cookie_name='buyer_session')
    return {'admin': admin_sess, 'buyer': buyer_sess}


@app.post('/auth/tg-login')
async def auth_tg_login(request: Request, response: JSONResponse):
    """Accept Telegram WebApp initData (or parsed data) and verify signature using TELEGRAM_BOT_TOKEN.
    Sets a short-lived `buyer_session` cookie on success so frontend doesn't need to pass buyer_id repeatedly.
    """
    try:
        body = await request.json()
    except Exception:
        body = {}
    initData = body.get('initData') or body.get('init_data') or body.get('data') or None
    parsed = None
    if isinstance(initData, dict):
        parsed = initData
    elif isinstance(initData, str):
        # parse query-string style initData -> dict
        from urllib.parse import parse_qsl
        parsed = dict(parse_qsl(initData))
    else:
        # check if frontend sent the raw WebApp.initDataUnsafe object
        parsed = body if isinstance(body, dict) else None

    if not parsed:
        raise HTTPException(status_code=400, detail='missing initData')

    if not verify_telegram_auth(parsed):
        raise HTTPException(status_code=401, detail='invalid telegram initData')

    # create buyer session cookie
    user_id = parsed.get('id') or parsed.get('user_id')
    username = parsed.get('username') or parsed.get('user') and parsed.get('user').get('username') if isinstance(parsed.get('user'), dict) else parsed.get('username')
    cookie_value, exp = make_session_cookie({'id': user_id, 'username': username, 'role': 'buyer'}, max_age=24*3600)
    resp = JSONResponse({'ok': True, 'user': {'id': user_id, 'username': username}})
    # buyer_session cookie follows COOKIE_SECURE setting
    resp.set_cookie('buyer_session', cookie_value, httponly=True, samesite='lax', secure=COOKIE_SECURE, path='/')
    return resp


@app.post('/admin/mark_paid/{order_id}', dependencies=[Depends(require_admin)])
async def admin_mark_paid(order_id: str):
    # manually mark order as paid and notify buyer (best-effort)
    db.execute('UPDATE orders SET status=? WHERE id=?', ('paid', order_id))
    db.commit()
    try:
        cur = db.execute('SELECT buyer_id,buyer_username,product,amount,currency,invoice_text,invoice_url FROM orders WHERE id=?', (order_id,))
        row = cur.fetchone()
        if row:
            b_id, b_un, prod, amt, curc, itext, iurl = row
            target = b_id or b_un
            if target and client and client.is_connected():
                text_to_send = itext or (iurl or '')
                await client.send_message(target, f"Статус заказа: оплачен\n{text_to_send}\n\nТовар: {prod} — {amt} {curc}")
    except Exception:
        pass
    return {'ok': True}


@app.post('/admin/resend_notification/{order_id}', dependencies=[Depends(require_admin)])
async def admin_resend_notification(order_id: str):
    # resend invoice_text (or invoice_url) to buyer (manual retry)
    cur = db.execute('SELECT buyer_id,buyer_username,invoice_text,invoice_url FROM orders WHERE id=?', (order_id,))
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail='Order not found')
    b_id, b_un, itext, iurl = row
    target = b_id or b_un
    if not target:
        raise HTTPException(status_code=400, detail='No buyer specified')
    payload = itext or iurl or 'Ссылка недоступна'
    if client and client.is_connected():
        try:
            await client.send_message(target, payload)
            return {'ok': True}
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))
    else:
        raise HTTPException(status_code=500, detail='Telegram client not connected')


@app.get('/admin/logs', dependencies=[Depends(require_admin)])
async def admin_logs(lines: int = 200):
    # return last N lines from invoices.log (best-effort)
    log_path = os.path.join(os.path.dirname(__file__), 'invoices.log')
    try:
        if not os.path.exists(log_path):
            return {'lines': []}
        with open(log_path, 'r', encoding='utf-8') as lf:
            data = lf.read().splitlines()
        return {'lines': data[-lines:]}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get('/admin/export', dependencies=[Depends(require_admin)])
async def admin_export():
    # export orders as CSV
    import csv
    from io import StringIO
    si = StringIO()
    writer = csv.writer(si)
    writer.writerow(['id','buyer_id','buyer_username','amount','currency','product','comment','status','invoice_text','invoice_url','error'])
    for o in db_list_orders():
        writer.writerow([o.get(k) for k in ['id','buyer_id','buyer_username','amount','currency','product','comment','status','invoice_text','invoice_url','error']])
    return JSONResponse(content={'csv': si.getvalue()})

@app.get('/rate')
async def get_rate():
    # expose RUB -> USD rate for the frontend display (demo)
    product_price_rub = 100
    product_price_usd = round(product_price_rub * RUB_TO_USD_RATE, 2)
    return {'rub_to_usd': RUB_TO_USD_RATE, 'product_price_rub': product_price_rub, 'product_price_usd': product_price_usd}


@app.get('/preview_check')
async def preview_check(request: Request):
    """Return whether preview gating is enabled and whether the current client
    already has a valid preview_session cookie.
    """
    enabled = bool(PREVIEW_PASSWORD)
    authed = bool(get_session_from_request(request, cookie_name='preview_session'))
    return {'enabled': enabled, 'authed': authed}


class PreviewAuthRequest(BaseModel):
    password: str


@app.post('/preview_auth')
async def preview_auth(body: PreviewAuthRequest, response: JSONResponse):
    """Verify preview password and set a short-lived `preview_session` cookie.
    This allows keeping the public storefront accessible in Telegram WebApp while
    gating normal browser access with a password.
    """
    if not PREVIEW_PASSWORD:
        raise HTTPException(status_code=400, detail='preview auth not enabled')
    if not hmac.compare_digest((body.password or ''), PREVIEW_PASSWORD):
        raise HTTPException(status_code=401, detail='invalid password')
    cookie_value, exp = make_session_cookie({'role': 'preview'}, max_age=3600)
    resp = JSONResponse({'ok': True, 'expires': exp})
    resp.set_cookie('preview_session', cookie_value, httponly=True, samesite='lax', secure=COOKIE_SECURE, path='/')
    return resp
