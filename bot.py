import os, json, time, requests
import pandas as pd
from datetime import datetime, timedelta, timezone

import os
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID   = "460693606"

STATE_FILE    = "shark_paper_bot_state.json"
TRADE_LOG_CSV = "shark_paper_trades_log.csv"
API_URL       = "https://api.sharkexchange.in/v1/market/klines?priceType=LAST_PRICE"
HEADERS       = {"User-Agent": "Mozilla/5.0", "Accept": "application/json", "Content-Type": "application/json", "Origin": "https://sharkexchange.in", "Referer": "https://sharkexchange.in/"}

INIT_CAP_INR  = 10000.0
INR_PER_USDT  = 90.0
INIT_CAP_USDT = round(INIT_CAP_INR / INR_PER_USDT, 2)
RISK_PCT      = 0.02
MIN_RANGE     = 12.0
RR_RATIO      = 2.0
MAKER_FEE     = 0.00016
TAKER_FEE     = 0.00040
SLIP_TP       = 0.05
SLIP_SL       = 0.10
ALLOWED_DAYS  = {0, 1, 3, 4}
IST           = timezone(timedelta(hours=5, minutes=30))

def send_tg(msg):
    print(f"[{datetime.now(IST).strftime('%H:%M:%S IST')}] {msg}\n", flush=True)
    if "YOUR_TELEGRAM" in TELEGRAM_BOT_TOKEN: return
    try:
        requests.post(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage", json={"chat_id": TELEGRAM_CHAT_ID, "text": msg, "parse_mode": "HTML"}, timeout=10)
    except Exception as e:
        print("TG Error:", e, flush=True)

def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r") as f: return json.load(f)
    return {"balance_usdt": INIT_CAP_USDT, "last_ts": 0, "sess_id": None, "lvl_1": None, "lvl_0": None, "lvl_075": None, "lvl_025": None, "locked": False, "in_rng_prev": False, "trend": 0, "trades_today": 0, "bucket": None, "last_close": None, "trade": None, "alerted": False}

def save_state(st):
    with open(STATE_FILE, "w") as f: json.dump(st, f, indent=2)

def fetch_candles(mins=180):
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    payload = {"pair": "XAUUSDT", "interval": "1m", "startTime": now_ms - mins * 60000, "endTime": now_ms, "limit": 1000}
    raw = requests.post(API_URL, json=payload, headers=HEADERS, timeout=15).json()
    data = raw.get("data") or raw.get("result") or raw.get("klines") or [] if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
    out = []
    for x in data:
        if isinstance(x, list) and len(x) >= 5:
            ts = int(float(x[0])) * (1000 if float(x[0]) < 1e11 else 1)
            out.append({"ts": ts, "h": float(x[2]), "l": float(x[3]), "c": float(x[4])})
        elif isinstance(x, dict):
            tr = x.get("timestamp") or x.get("time") or x.get("openTime")
            if tr is not None:
                ts = int(float(tr)) * (1000 if float(tr) < 1e11 else 1)
                out.append({"ts": ts, "h": float(x.get("high") or x.get("h")), "l": float(x.get("low") or x.get("l")), "c": float(x.get("close") or x.get("c"))})
    out.sort(key=lambda k: k["ts"])
    return out

def close_trade(st, ext_p, ext_dt, reason):
    t = st["trade"]
    raw = (ext_p - t["ent"]) if t["side"] == "LONG" else (t["ent"] - ext_p)
    fee = (t["ent"] * MAKER_FEE) + (ext_p * (MAKER_FEE if reason == "TP_HIT" else TAKER_FEE)) + (SLIP_TP if reason == "TP_HIT" else SLIP_SL)
    net_pts = raw - fee
    net_usdt = round(net_pts * t["qty"], 4)
    st["balance_usdt"] = round(st["balance_usdt"] + net_usdt, 4)
    bal_inr = round(st["balance_usdt"] * INR_PER_USDT, 2)
    icon = "✅" if net_usdt >= 0 else "❌"
    send_tg(f"{icon} <b>CLOSED ({reason})</b> | {t['side']} {t['qty']} XAU\nEntry: {t['ent']:.2f} → Exit: {ext_p:.2f}\nNet: <b>{net_usdt:+.2f} USDT (₹{net_usdt*INR_PER_USDT:+.0f})</b>\n💰 Balance: <b>{st['balance_usdt']:.2f} USDT (₹{bal_inr:,.0f})</b>")
    row = pd.DataFrame([{"Entry_IST": t["ent_dt"], "Exit_IST": ext_dt.strftime("%Y-%m-%d %H:%M"), "Side": t["side"], "Qty": t["qty"], "Entry": t["ent"], "Exit": ext_p, "Reason": reason, "Net_USDT": net_usdt, "Bal_USDT": st["balance_usdt"]}])
    row.to_csv(TRADE_LOG_CSV, mode="a", header=not os.path.exists(TRADE_LOG_CSV), index=False)
    st["trade"] = None

def process_candle(c, st):
    dt = datetime.fromtimestamp(c["ts"] / 1000.0, tz=IST)
    hhmm, mins, dow = dt.hour * 100 + dt.minute, dt.hour * 60 + dt.minute, dt.weekday()
    sh_dt = dt - timedelta(minutes=330)
    sid, sdow = sh_dt.strftime("%Y-%m-%d"), sh_dt.weekday()

    if st["sess_id"] != sid:
        if st["trade"]: close_trade(st, c["c"], dt, "SESS_RESET")
        st.update({"sess_id": sid, "lvl_1": None, "lvl_0": None, "lvl_075": None, "lvl_025": None, "locked": False, "in_rng_prev": False, "trend": 0, "trades_today": 0, "bucket": None, "last_close": None, "alerted": False})

    if dow in (5, 6): return
    in_rng = (530 <= hhmm < 630)
    in_trd = (hhmm >= 630) or (hhmm < 500)
    diff = (mins - 390) % 1440
    bkt = diff // 60

    if st["bucket"] is not None and bkt != st["bucket"]:
        if st["locked"] and in_trd and st["trend"] == 0 and not st["trade"] and st["last_close"] is not None:
            if (st["lvl_1"] - st["lvl_0"]) >= MIN_RANGE and sdow in ALLOWED_DAYS:
                if st["last_close"] > st["lvl_1"]:
                    st["trend"] = 1
                    send_tg(f"📈 <b>BULLISH BREAKOUT</b> ({dt.strftime('%H:%M IST')})\nLimit BUY Retest: <b>{st['lvl_075']:.2f}</b> | SL: {st['lvl_025']:.2f}")
                elif st["last_close"] < st["lvl_0"]:
                    st["trend"] = -1
                    send_tg(f"📉 <b>BEARISH BREAKOUT</b> ({dt.strftime('%H:%M IST')})\nLimit SELL Retest: <b>{st['lvl_025']:.2f}</b> | SL: {st['lvl_075']:.2f}")
    st["bucket"] = bkt

    if in_rng:
        st["locked"] = False
        st["lvl_1"] = c["h"] if st["lvl_1"] is None else max(st["lvl_1"], c["h"])
        st["lvl_0"] = c["l"] if st["lvl_0"] is None else min(st["lvl_0"], c["l"])
        rng = st["lvl_1"] - st["lvl_0"]
        st["lvl_075"], st["lvl_025"], st["in_rng_prev"] = round(st["lvl_0"] + rng * 0.75, 2), round(st["lvl_0"] + rng * 0.25, 2), True

    if (not in_rng) and st["in_rng_prev"] and st["lvl_1"] is not None:
        st["locked"], st["in_rng_prev"] = True, False
        rng_sz = round(st["lvl_1"] - st["lvl_0"], 2)
        if not st["alerted"]:
            st["alerted"] = True
            msg = "✅ ACTIVE" if (sdow in ALLOWED_DAYS and rng_sz >= MIN_RANGE) else f"⛔ SKIPPED ({sh_dt.strftime('%A')}, Rng={rng_sz})"
            send_tg(f"🌅 <b>RANGE LOCKED</b> | High: {st['lvl_1']:.2f} | Low: {st['lvl_0']:.2f} | Rng: {rng_sz} pts\nBuy 0.75: {st['lvl_075']:.2f} | Sell 0.25: {st['lvl_025']:.2f} | {msg}")

    t = st["trade"]
    if t:
        if t["side"] == "LONG":
            if c["l"] <= t["sl"]: close_trade(st, t["sl"], dt, "SL_HIT")
            elif c["h"] >= t["tp"]: close_trade(st, t["tp"], dt, "TP_HIT")
        else:
            if c["h"] >= t["sl"]: close_trade(st, t["sl"], dt, "SL_HIT")
            elif c["l"] <= t["tp"]: close_trade(st, t["tp"], dt, "TP_HIT")

    if st["trade"] and not in_trd:
        close_trade(st, c["c"], dt, "0500_EOD")

    if st["locked"] and in_trd and sdow in ALLOWED_DAYS and (0 <= diff < 690) and st["trend"] != 0 and st["trades_today"] == 0 and not st["trade"]:
        r_pts = abs(st["lvl_075"] - st["lvl_025"])
        qty = max(0.002, round((st["balance_usdt"] * RISK_PCT) / r_pts, 3))
        if st["trend"] == 1 and c["l"] <= st["lvl_075"]:
            tp = round(st["lvl_075"] + r_pts * RR_RATIO, 2)
            st["trades_today"] = 1
            st["trade"] = {"side": "LONG", "ent": st["lvl_075"], "sl": st["lvl_025"], "tp": tp, "qty": qty, "ent_dt": dt.strftime("%Y-%m-%d %H:%M")}
            send_tg(f"🟢 <b>PAPER BUY</b> @ <b>{st['lvl_075']:.2f}</b> | Qty: {qty} | SL: {st['lvl_025']:.2f} | TP: {tp:.2f}")
            if c["l"] <= st["lvl_025"]: close_trade(st, st["lvl_025"], dt, "SL_SAME_1M")
        elif st["trend"] == -1 and c["h"] >= st["lvl_025"]:
            tp = round(st["lvl_025"] - r_pts * RR_RATIO, 2)
            st["trades_today"] = 1
            st["trade"] = {"side": "SHORT", "ent": st["lvl_025"], "sl": st["lvl_075"], "tp": tp, "qty": qty, "ent_dt": dt.strftime("%Y-%m-%d %H:%M")}
            send_tg(f"🔴 <b>PAPER SELL</b> @ <b>{st['lvl_025']:.2f}</b> | Qty: {qty} | SL: {st['lvl_075']:.2f} | TP: {tp:.2f}")
            if c["h"] >= st["lvl_075"]: close_trade(st, st["lvl_075"], dt, "SL_SAME_1M")

    st["last_close"] = c["c"]

def run():
    st = load_state()
    send_tg(f"🤖 <b>Shark XAUUSDT Paper Bot Live!</b>\nBalance: <b>{st['balance_usdt']:.2f} USDT (₹{st['balance_usdt']*INR_PER_USDT:,.0f})</b>")
    while True:
        try:
            cs = fetch_candles(180)
            for c in (cs[:-1] if len(cs) > 1 else []):
                if c["ts"] > st["last_ts"]:
                    process_candle(c, st)
                    st["last_ts"] = c["ts"]
            save_state(st)
        except Exception as e:
            print(f"[{datetime.now(IST).strftime('%H:%M:%S')}] Error:", e, flush=True)
        time.sleep(max(5, 63 - datetime.now(timezone.utc).second))

if __name__ == "__main__":
    run()
