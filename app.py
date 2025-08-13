
import os, json, time, threading, requests
from html import escape as html_escape
from datetime import datetime, timezone
from contextlib import suppress

# --- optional .env support ---
try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

# ========= ENV / CONFIG =========
OANDA_ACCOUNT_ID   = os.environ.get("OANDA_ACCOUNT_ID", "")
OANDA_API_KEY      = os.environ.get("OANDA_API_KEY", "")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID   = os.environ.get("TELEGRAM_CHAT_ID", "")

COMPACT_MESSAGES = os.environ.get("COMPACT_MESSAGES","true").lower() in ("1","true","yes","y")
QUIET_RECONNECT  = os.environ.get("QUIET_RECONNECT","false").lower() in ("1","true","yes","y")
SHOW_CANCELS     = os.environ.get("SHOW_CANCELS","false").lower() in ("1","true","yes","y")
OANDA_ENV        = os.environ.get("OANDA_ENV","practice").strip().lower()  # "practice" or "live"

REST_BASE   = f"https://api-fx{OANDA_ENV}.oanda.com/v3"
STREAM_BASE = f"https://stream-fx{OANDA_ENV}.oanda.com/v3"

STATE_FILE = "last_id.txt"   # persists last processed tx id between runs

# HTTP session for REST
s_rest = requests.Session()
if OANDA_API_KEY:
    s_rest.headers.update({"Authorization": f"Bearer {OANDA_API_KEY}"})

# ========= Telegram helpers =========
def send_tg(text: str, preview=False, retries=4):
    """Telegram sender with HTML parse mode + retry/backoff."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("[WARN] Telegram env vars missing; skipping send.")
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML",
               "disable_web_page_preview": not preview}
    backoff = 1.5
    for _ in range(retries):
        try:
            r = requests.post(url, json=payload, timeout=15)
            if r.status_code == 200:
                return True
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(backoff); backoff *= 1.7; continue
            # other errors: log quietly
            return False
        except requests.RequestException:
            time.sleep(backoff); backoff *= 1.7
    return False

def safe(v): return html_escape(str(v) if v is not None else "")
def bold(s): return f"<b>{s}</b>"
def mono(s): return f"<code>{safe(s)}</code>"

def side_from_units(units):
    try: return "BUY 🟢" if float(units) > 0 else "SELL 🔴"
    except: return "—"

def fmt_money(v):
    try: return f"${float(v):,.2f}"
    except: return str(v)

def fmt_price(v, instrument=None):
    try: f = float(v)
    except: return str(v)
    return f"{f:.5f}" if instrument and "_" in instrument else f"{f:.2f}"

def fmt_int(v):
    try: return f"{int(float(v)):,}"
    except: return str(v)

def fmt_time(iso):
    try:
        dt = datetime.fromisoformat(iso.replace("Z","+00:00")).astimezone(timezone.utc)
        return dt.strftime("%Y-%m-%d %H:%M:%S UTC")
    except: return iso or ""

# ========= OANDA REST helpers (/status) =========
def get_account_summary():
    r = s_rest.get(f"{REST_BASE}/accounts/{OANDA_ACCOUNT_ID}/summary", timeout=15); r.raise_for_status()
    return r.json()["account"]

def get_open_positions():
    r = s_rest.get(f"{REST_BASE}/accounts/{OANDA_ACCOUNT_ID}/openPositions", timeout=15); r.raise_for_status()
    return r.json().get("positions", [])

def latest_tx_id():
    """Fetch the latest tx id once to seed LAST_TX_ID if we have no state."""
    try:
        r = s_rest.get(f"{REST_BASE}/accounts/{OANDA_ACCOUNT_ID}/transactions",
                       params={"count": 1}, timeout=15)
        r.raise_for_status()
        txs = r.json().get("transactions", [])
        if txs:
            return int(txs[-1]["id"])
    except Exception:
        pass
    return None

# ========= Message builders =========
def msg_open(tx):
    if COMPACT_MESSAGES:
        return (f"OPEN ✅ {safe(tx.get('instrument'))} "
                f"{side_from_units(tx.get('units'))} "
                f"{mono(fmt_int(tx.get('units')))} @ {mono(fmt_price(tx.get('price'), tx.get('instrument')))}")
    body = [
        f"{bold('Order Filled (OPEN)')} ✅",
        f"{bold('Instrument')}: {safe(tx.get('instrument'))}",
        f"{bold('Side')}: {safe(side_from_units(tx.get('units')))}",
        f"{bold('Units')}: {mono(fmt_int(tx.get('units')))}",
        f"{bold('Price')}: {mono(fmt_price(tx.get('price'), tx.get('instrument')))}",
        f"{bold('Time')}: {mono(fmt_time(tx.get('time')))}",
    ]
    if tx.get("reason"): body.append(f"{bold('Reason')}: {safe(tx.get('reason'))}")
    return "\n".join(body)

def msg_close(tx):
    realized = 0.0
    for k in ("pl","realizedPL"):
        try: realized += float(tx.get(k,0) or 0)
        except: pass
    for c in (tx.get("tradesClosed") or []):
        try: realized += float(c.get("realizedPL",0) or 0)
        except: pass
    if COMPACT_MESSAGES:
        return (f"CLOSE ✅ {safe(tx.get('instrument'))} "
                f"P/L {mono(fmt_money(realized))} @ {mono(fmt_price(tx.get('price'), tx.get('instrument')))}")
    body = [
        f"{bold('Order Filled (CLOSE)')} ✅",
        f"{bold('Instrument')}: {safe(tx.get('instrument'))}",
        f"{bold('Realized P/L')}: {mono(fmt_money(realized))}",
        f"{bold('Close Price')}: {mono(fmt_price(tx.get('price'), tx.get('instrument')))}",
        f"{bold('Time')}: {mono(fmt_time(tx.get('time')))}",
    ]
    if tx.get("reason"): body.append(f"{bold('Reason')}: {safe(tx.get('reason'))}")
    return "\n".join(body)

def msg_tp_sl(tx, label):
    realized = tx.get("pl") or tx.get("realizedPL") or 0
    if COMPACT_MESSAGES:
        return (f"{label} 🏁 {safe(tx.get('instrument'))} "
                f"P/L {mono(fmt_money(realized))} @ {mono(fmt_price(tx.get('price'), tx.get('instrument')))}")
    body = [
        f"{bold(label)} 🏁",
        f"{bold('Instrument')}: {safe(tx.get('instrument'))}",
        f"{bold('Realized P/L')}: {mono(fmt_money(realized))}",
        f"{bold('Fill Price')}: {mono(fmt_price(tx.get('price'), tx.get('instrument')))}",
        f"{bold('Time')}: {mono(fmt_time(tx.get('time')))}",
    ]
    return "\n".join(body)

def msg_info(tx, label=None):
    label = (label or tx.get('type','Info')).title()
    if COMPACT_MESSAGES:
        return f"{label} ℹ️ {safe(tx.get('instrument') or '')} {mono(fmt_time(tx.get('time')))}"
    body = [
        f"{bold(label)} ℹ️",
        f"{bold('Instrument')}: {safe(tx.get('instrument') or '')}",
        f"{bold('Time')}: {mono(fmt_time(tx.get('time')))}",
    ]
    if tx.get("reason"): body.append(f"{bold('Reason')}: {safe(tx.get('reason'))}")
    return "\n".join(body)

def build_message_from_transaction(tx):
    ttype = tx.get("type")
    if ttype == "ORDER_FILL":
        if tx.get("tradeOpened"): return msg_open(tx)
        if tx.get("tradesClosed") or tx.get("tradeClosed"): return msg_close(tx)
        return msg_close(tx)
    if ttype == "TAKE_PROFIT_ORDER_FILLED":        return msg_tp_sl(tx, "Take Profit Hit")
    if ttype == "STOP_LOSS_ORDER_FILLED":          return msg_tp_sl(tx, "Stop Loss Hit")
    if ttype == "TRAILING_STOP_LOSS_ORDER_FILLED": return msg_tp_sl(tx, "Trailing SL Hit")
    if ttype in ("ORDER_CANCEL","ORDER_REISSUE"):  return msg_info(tx, ttype.replace("_"," ").title())
    brief = {k: tx.get(k) for k in ['instrument','time','type','price','units','pl','realizedPL','id']}
    return f"{bold('Event')}: {safe(ttype)}\n{mono(json.dumps(brief, indent=2))}"

# ========= Backfill / state =========
LAST_TX_ID = None
processed_ids = set()  # dedup

def load_last_id():
    global LAST_TX_ID
    try:
        with open(STATE_FILE, "r") as f:
            LAST_TX_ID = int(f.read().strip())
    except Exception:
        LAST_TX_ID = None

def save_last_id():
    if LAST_TX_ID is None: return
    try:
        with open(STATE_FILE, "w") as f:
            f.write(str(LAST_TX_ID))
    except Exception:
        pass

def record_tx_id(tx):
    """Update LAST_TX_ID and dedup set."""
    global LAST_TX_ID
    try:
        txid = int(tx.get("id"))
    except Exception:
        return
    processed_ids.add(txid)
    if len(processed_ids) > 5000:  # keep small
        processed_ids.clear(); processed_ids.add(txid)
    if LAST_TX_ID is None or txid > LAST_TX_ID:
        LAST_TX_ID = txid
        save_last_id()

def already_processed(tx):
    try:
        return int(tx.get("id")) in processed_ids
    except Exception:
        return False

def fetch_since(last_id):
    """Pull missed transactions since last_id via REST and return ascending."""
    if last_id is None:
        return []
    try:
        r = s_rest.get(
            f"{REST_BASE}/accounts/{OANDA_ACCOUNT_ID}/transactions/sinceid",
            params={"id": last_id},
            timeout=15
        )
        r.raise_for_status()
        return r.json().get("transactions", [])
    except requests.RequestException as e:
        if not QUIET_RECONNECT:
            send_tg(f"⚠️ Backfill error: {e}")
        return []

# ========= Streaming (HTTP chunked, NOT WebSocket) =========
def stream_transactions():
    url = f"{STREAM_BASE}/accounts/{OANDA_ACCOUNT_ID}/transactions/stream"
    headers = {"Authorization": f"Bearer {OANDA_API_KEY}"}
    with requests.get(url, headers=headers, stream=True, timeout=90) as r:
        r.raise_for_status()
        for line in r.iter_lines(decode_unicode=True):
            if not line:
                continue
            with suppress(json.JSONDecodeError):
                data = json.loads(line)
                if data.get("type") == "HEARTBEAT":
                    continue
                tx = data.get("transaction") or data
                if not isinstance(tx, dict):
                    continue
                if already_processed(tx):
                    continue

                # record id first so we won't re-send on crash
                record_tx_id(tx)

                ttype = tx.get("type")
                interesting = {
                    "ORDER_FILL",
                    "TAKE_PROFIT_ORDER_FILLED",
                    "STOP_LOSS_ORDER_FILLED",
                    "TRAILING_STOP_LOSS_ORDER_FILLED",
                }
                if SHOW_CANCELS:
                    interesting |= {"ORDER_CANCEL", "ORDER_REISSUE"}

                if ttype in interesting:
                    msg = build_message_from_transaction(tx)
                    print(msg, flush=True)
                    send_tg(msg)

# ========= /status command (polling) =========
def get_updates_and_reply_status():
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates"
    offset = None
    while True:
        try:
            params = {"timeout": 30}
            if offset: params["offset"] = offset
            r = requests.get(url, params=params, timeout=35)
            r.raise_for_status()
            for u in r.json().get("result", []):
                offset = u["update_id"] + 1
                msg = u.get("message") or {}
                if str(msg.get("chat", {}).get("id")) != str(TELEGRAM_CHAT_ID):
                    continue
                text = (msg.get("text") or "").strip().lower()
                if text in ("/status","status"):
                    try:
                        acc = get_account_summary()
                        pos = get_open_positions()
                        lines = [
                            f"{bold('Account')}: {mono(acc.get('id'))}",
                            f"{bold('Balance')}: {mono(fmt_money(acc.get('balance')))}",
                            f"{bold('NAV')}: {mono(fmt_money(acc.get('NAV')))}",
                            f"{bold('Unrealized P/L')}: {mono(fmt_money(acc.get('unrealizedPL')))}",
                            f"{bold('Open Positions')}: {len(pos)}",
                        ]
                        for p in pos[:20]:
                            inst = p.get('instrument')
                            longu = p.get('long',{}).get('units')
                            shortu= p.get('short',{}).get('units')
                            if longu and float(longu)!=0:
                                lines.append(f"• {safe(inst)} {mono('LONG '+fmt_int(longu))}")
                            if shortu and float(shortu)!=0:
                                lines.append(f"• {safe(inst)} {mono('SHORT '+fmt_int(shortu))}")
                        send_tg("\n".join(lines))
                    except Exception as e:
                        send_tg(f"❌ {e}")
        except Exception:
            time.sleep(2)

# ========= Main =========
if __name__ == "__main__":
    # load persisted id; seed to most recent so we don't dump historical backlog
    load_last_id()
    if LAST_TX_ID is None:
        seeded = latest_tx_id()
        if seeded is not None:
            LAST_TX_ID = seeded
            save_last_id()

    send_tg("▶️ OANDA (practice) notifier starting…")

    # start /status listener
    threading.Thread(target=get_updates_and_reply_status, daemon=True).start()

    while True:
        try:
            # backfill before connecting so we never miss prior events
            for tx in fetch_since(LAST_TX_ID):
                if already_processed(tx):
                    continue
                record_tx_id(tx)
                send_tg(build_message_from_transaction(tx))

            # then stream (HTTP chunked, reliable)
            stream_transactions()

        except requests.RequestException as e:
            if not QUIET_RECONNECT:
                send_tg(f"⚠️ Stream error, reconnecting in 5s…")
            # catch up any missed events
            for tx in fetch_since(LAST_TX_ID):
                if already_processed(tx):
                    continue
                record_tx_id(tx)
                send_tg(build_message_from_transaction(tx))
            time.sleep(5)

        except Exception as e:
            if not QUIET_RECONNECT:
                send_tg(f"❌ Unexpected error, reconnecting in 10s…")
            for tx in fetch_since(LAST_TX_ID):
                if already_processed(tx):
                    continue
                record_tx_id(tx)
                send_tg(build_message_from_transaction(tx))
            time.sleep(10)
