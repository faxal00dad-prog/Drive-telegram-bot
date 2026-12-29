import asyncio
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
import requests
import websockets

# ================== USER SETTINGS (ENV ya yahan direct daalein) ==================
BOT_TOKEN = os.environ.get("BOT_TOKEN", "YAHAN_APNA_BOT_TOKEN_DAALEIN")
CHAT_ID = os.environ.get("CHAT_ID", "YAHAN_APNA_CHAT_ID_DAALEIN")

SYMBOL = os.environ.get("SYMBOL", "1HZ100V")        # e.g. 1HZ100V, R_100, frxEURUSD, frxXAUUSD
GRANULARITY = int(os.environ.get("GRANULARITY", "60"))  # 60=1m, 120=2m, 180=3m, 300=5m, 900=15m, 1800=30m
RR_RATIO = float(os.environ.get("RR_RATIO", "3"))   # 2, 3, or 4
USE_S1 = os.environ.get("USE_S1", "1") == "1"       # Strategy 1: Sweep -> Shift -> Gap
USE_S2 = os.environ.get("USE_S2", "1") == "1"       # Strategy 2: Sweep + BOS + FVG + Golden Pocket
# =================================================================================

DERIV_WS_URL = "wss://api.derivws.com/trading/v1/options/ws/public"

candles = []
open_trade = None
stats = {"wins": 0, "losses": 0}
last_signal_key = ""
last_warn_epoch = None


def price_decimals(sym: str) -> int:
    if sym == "frxXAUUSD":
        return 2
    if sym.startswith("frx") and sym.endswith("JPY"):
        return 3
    if sym.startswith("frx"):
        return 5
    return 2


def fmt(val: float, sym: str = SYMBOL) -> str:
    return f"{val:.{price_decimals(sym)}f}"


def send_telegram(text: str) -> None:
    if not BOT_TOKEN or "YAHAN_APNA" in BOT_TOKEN or not CHAT_ID or "YAHAN_APNA" in CHAT_ID:
        print("[Telegram skipped - missing BOT_TOKEN/CHAT_ID]", text)
        return
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    try:
        requests.post(
            url,
            json={"chat_id": CHAT_ID, "text": text, "disable_web_page_preview": True},
            timeout=10,
        )
    except Exception as exc:
        print("Telegram send error:", exc)


def calc_atr(bars, period: int = 14) -> float:
    if len(bars) < 2:
        return 0.5
    start = max(1, len(bars) - period)
    trs = []
    for i in range(start, len(bars)):
        cur, prev = bars[i], bars[i - 1]
        trs.append(max(cur["h"] - cur["l"], abs(cur["h"] - prev["c"]), abs(cur["l"] - prev["c"])))
    return sum(trs) / len(trs) if trs else 0.5


def find_fvgs(bars, min_size: float = 0.0):
    zones = []
    for i in range(2, len(bars)):
        c0, c2 = bars[i - 2], bars[i]
        if c0["l"] > c2["h"] and (c0["l"] - c2["h"]) >= min_size:
            zones.append({"type": "BEAR_FVG", "idx": i - 1, "top": c0["l"], "bottom": c2["h"]})
        elif c0["h"] < c2["l"] and (c2["l"] - c0["h"]) >= min_size:
            zones.append({"type": "BULL_FVG", "idx": i - 1, "top": c2["l"], "bottom": c0["h"]})
    return zones


def evaluate_s1(bars, rr: float):
    """Strategy 1: Sweep -> Shift (MSS) -> Gap (FVG)"""
    n = len(bars)
    swing_w, recent_w = 18, 9
    if n < swing_w + recent_w:
        return None
    atr = calc_atr(bars, 14)
    fvgs = find_fvgs(bars, atr * 0.1)
    prior_end = n - recent_w
    prior = bars[prior_end - swing_w : prior_end]
    recent = bars[prior_end:]

    bsl = max(b["h"] for b in prior)
    ssl = min(b["l"] for b in prior)
    recent_low_ref = min(b["l"] for b in prior[-6:])
    recent_high_ref = max(b["h"] for b in prior[-6:])
    last = bars[-1]

    # SELL
    sh_idx, sh_price = -1, float("-inf")
    for k, b in enumerate(recent):
        if b["h"] > bsl and b["h"] > sh_price:
            sh_price, sh_idx = b["h"], prior_end + k
    shift_down = sh_idx != -1 and any(bars[i]["c"] < recent_low_ref for i in range(sh_idx + 1, n))
    bear_fvg = next((z for z in reversed(fvgs) if z["type"] == "BEAR_FVG" and z["idx"] >= max(0, sh_idx)), None)

    # BUY
    sl_idx, sl_price = -1, float("inf")
    for k, b in enumerate(recent):
        if b["l"] < ssl and b["l"] < sl_price:
            sl_price, sl_idx = b["l"], prior_end + k
    shift_up = sl_idx != -1 and any(bars[i]["c"] > recent_high_ref for i in range(sl_idx + 1, n))
    bull_fvg = next((z for z in reversed(fvgs) if z["type"] == "BULL_FVG" and z["idx"] >= max(0, sl_idx)), None)

    sell_ok = sh_idx != -1 and shift_down and bear_fvg is not None
    buy_ok = sl_idx != -1 and shift_up and bull_fvg is not None
    if not sell_ok and not buy_ok:
        return None

    side = "SELL" if (sell_ok and (not buy_ok or sh_idx >= sl_idx)) else "BUY"
    min_floor = atr * 0.2 if atr > 0 else 0.0001
    if side == "SELL":
        entry = (bear_fvg["top"] + bear_fvg["bottom"]) / 2 if bear_fvg else last["c"]
        sl = sh_price + atr * 0.35
        risk = max(sl - entry, atr * 0.5, min_floor)
        tp = entry - risk * rr
        return {"strat": "S1", "name": "Sweep → Shift → Gap", "side": "SELL", "entry": entry, "sl": sl, "tp": tp, "idx": sh_idx}
    else:
        entry = (bull_fvg["top"] + bull_fvg["bottom"]) / 2 if bull_fvg else last["c"]
        sl = sl_price - atr * 0.35
        risk = max(entry - sl, atr * 0.5, min_floor)
        tp = entry + risk * rr
        return {"strat": "S1", "name": "Sweep → Shift → Gap", "side": "BUY", "entry": entry, "sl": sl, "tp": tp, "idx": sl_idx}


def evaluate_s2(bars, rr: float):
    """Strategy 2: Sweep + BOS + FVG + Golden Pocket (0.618 - 0.786)"""
    n = len(bars)
    swing_w, recent_w = 18, 9
    if n < swing_w + recent_w:
        return None
    atr = calc_atr(bars, 14)
    fvgs = find_fvgs(bars, atr * 0.08)
    prior_end = n - recent_w
    prior = bars[prior_end - swing_w : prior_end]
    recent = bars[prior_end:]

    bsl = max(b["h"] for b in prior)
    ssl = min(b["l"] for b in prior)
    bos_high = max(b["h"] for b in prior[-8:])
    bos_low = min(b["l"] for b in prior[-8:])

    # BUY
    sl_idx, sl_price = -1, float("inf")
    for k, b in enumerate(recent):
        if b["l"] < ssl and b["l"] < sl_price:
            sl_price, sl_idx = b["l"], prior_end + k
    bos_up = sl_idx != -1 and any(bars[i]["c"] > bos_high for i in range(sl_idx + 1, n))
    bull_fvg = next((z for z in reversed(fvgs) if z["type"] == "BULL_FVG" and z["idx"] >= max(0, sl_idx)), None)
    buy_entry = None
    if sl_idx != -1 and bos_up and bull_fvg:
        leg_high = max(b["h"] for b in bars[sl_idx:])
        if leg_high > sl_price:
            rng = leg_high - sl_price
            gp_top = leg_high - rng * 0.618
            gp_bot = leg_high - rng * 0.786
            ov_top = min(gp_top, bull_fvg["top"])
            ov_bot = max(gp_bot, bull_fvg["bottom"])
            if ov_top >= ov_bot:
                buy_entry = (ov_top + ov_bot) / 2

    # SELL
    sh_idx, sh_price = -1, float("-inf")
    for k, b in enumerate(recent):
        if b["h"] > bsl and b["h"] > sh_price:
            sh_price, sh_idx = b["h"], prior_end + k
    bos_dn = sh_idx != -1 and any(bars[i]["c"] < bos_low for i in range(sh_idx + 1, n))
    bear_fvg = next((z for z in reversed(fvgs) if z["type"] == "BEAR_FVG" and z["idx"] >= max(0, sh_idx)), None)
    sell_entry = None
    if sh_idx != -1 and bos_dn and bear_fvg:
        leg_low = min(b["l"] for b in bars[sh_idx:])
        if sh_price > leg_low:
            rng = sh_price - leg_low
            gp_bot = leg_low + rng * 0.618
            gp_top = leg_low + rng * 0.786
            ov_top = min(gp_top, bear_fvg["top"])
            ov_bot = max(gp_bot, bear_fvg["bottom"])
            if ov_top >= ov_bot:
                sell_entry = (ov_top + ov_bot) / 2

    if buy_entry is None and sell_entry is None:
        return None
    side = "BUY" if (buy_entry is not None and (sell_entry is None or sl_idx >= sh_idx)) else "SELL"
    min_floor = atr * 0.2 if atr > 0 else 0.0001
    if side == "BUY":
        sl = sl_price - atr * 0.25
        risk = max(buy_entry - sl, atr * 0.5, min_floor)
        tp = buy_entry + risk * rr
        return {"strat": "S2", "name": "Golden Pocket (4/4)", "side": "BUY", "entry": buy_entry, "sl": sl, "tp": tp, "idx": sl_idx}
    else:
        sl = sh_price + atr * 0.25
        risk = max(sl - sell_entry, atr * 0.5, min_floor)
        tp = sell_entry - risk * rr
        return {"strat": "S2", "name": "Golden Pocket (4/4)", "side": "SELL", "entry": sell_entry, "sl": sl, "tp": tp, "idx": sh_idx}


def check_health_warning(trade, bar_list):
    global last_warn_epoch
    if len(bar_list) < 3:
        return
    last, prev = bar_list[-1], bar_list[-2]
    if last_warn_epoch == last["t"]:
        return
    risk = max(abs(trade["entry"] - trade["sl"]), 0.0001)
    r = (last["c"] - trade["entry"]) / risk if trade["side"] == "BUY" else (trade["entry"] - last["c"]) / risk
    body = abs(last["c"] - last["o"])
    prev_body = abs(prev["c"] - prev["o"])
    is_bull = last["c"] >= last["o"]
    is_prev_bull = prev["c"] >= prev["o"]

    reasons = []
    if trade["side"] == "BUY":
        upper_wick = last["h"] - max(last["o"], last["c"])
        if not is_bull and body > prev_body * 0.9 and body > 0:
            reasons.append("strong bearish candle")
        if upper_wick > max(body * 1.4, risk * 0.2):
            reasons.append("rejection wick")
        if not is_bull and not is_prev_bull:
            reasons.append("2 opposite candles")
        if r <= -0.35:
            reasons.append("price near SL")
    else:
        lower_wick = min(last["o"], last["c"]) - last["l"]
        if is_bull and body > prev_body * 0.9 and body > 0:
            reasons.append("strong bullish candle")
        if lower_wick > max(body * 1.4, risk * 0.2):
            reasons.append("rejection wick")
        if is_bull and is_prev_bull:
            reasons.append("2 opposite candles")
        if r <= -0.35:
            reasons.append("price near SL")

    if len(reasons) >= 2 or r <= -0.55:
        last_warn_epoch = last["t"]
        send_telegram(
            f"🚨 REVERSAL WARNING ({r:+.2f}R)\n"
            f"Pair: {SYMBOL} | {trade['side']} [{trade['strat']}]\n"
            f"Reason: {', '.join(reasons[:2])}\n"
            f"Ehtiyat rakhein — market opposite ja rahi hai!"
        )


def process_bar(bar):
    global open_trade, last_signal_key, last_warn_epoch
    if open_trade:
        result = None
        if open_trade["side"] == "BUY":
            if bar["l"] <= open_trade["sl"]:
                result = "LOSS"
            elif bar["h"] >= open_trade["tp"]:
                result = "WIN"
        else:
            if bar["h"] >= open_trade["sl"]:
                result = "LOSS"
            elif bar["l"] <= open_trade["tp"]:
                result = "WIN"

        if result:
            if result == "WIN":
                stats["wins"] += 1
            else:
                stats["losses"] += 1
            total = stats["wins"] + stats["losses"]
            wr = (stats["wins"] / total * 100) if total else 0.0
            emoji = "✅" if result == "WIN" else "❌"
            send_telegram(
                f"{emoji} {result} · {'TP HIT' if result == 'WIN' else 'SL HIT'}\n"
                f"Pair: {SYMBOL} | {open_trade['side']} [{open_trade['strat']}]\n"
                f"Record: {stats['wins']}W / {stats['losses']}L ({wr:.1f}% Win Rate)"
            )
            open_trade = None
            last_warn_epoch = None
        else:
            check_health_warning(open_trade, candles)
        return

    sig = None
    if USE_S1:
        sig = evaluate_s1(candles, RR_RATIO)
    if not sig and USE_S2:
        sig = evaluate_s2(candles, RR_RATIO)

    if sig:
        key = f"{SYMBOL}-{sig['strat']}-{sig['side']}-{sig['idx']}"
        if key != last_signal_key:
            last_signal_key = key
            open_trade = sig
            last_warn_epoch = None
            arrow = "🟢 ▲ BUY" if sig["side"] == "BUY" else "🔴 ▼ SELL"
            send_telegram(
                f"{arrow} SIGNAL [{sig['strat']}: {sig['name']}]\n"
                f"Pair: {SYMBOL} ({GRANULARITY // 60}m) | RR 1:{RR_RATIO:g}\n"
                f"Entry: {fmt(sig['entry'])}\n"
                f"SL: {fmt(sig['sl'])}\n"
                f"TP: {fmt(sig['tp'])}"
            )


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK - Deriv Telegram Bot running")

    def log_message(self, format, *args):
        return


def start_health_server():
    port = int(os.environ.get("PORT", "0"))
    if port > 0:
        server = HTTPServer(("0.0.0.0", port), HealthHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        print(f"Health server running on port {port}")


async def run_bot():
    start_health_server()
    send_telegram(
        f"🤖 Bot Started (24/7)\n"
        f"Pair: {SYMBOL} ({GRANULARITY // 60}m) | RR 1:{RR_RATIO:g}\n"
        f"Strategies: {'S1 ' if USE_S1 else ''}{'S2' if USE_S2 else ''}"
    )

    while True:
        try:
            async with websockets.connect(DERIV_WS_URL, ping_interval=20, ping_timeout=15) as ws:
                print(f"Connected to Deriv ({SYMBOL}, {GRANULARITY}s)")
                await ws.send(json.dumps({
                    "ticks_history": SYMBOL,
                    "adjust_start_time": 1,
                    "count": 100,
                    "end": "latest",
                    "style": "candles",
                    "granularity": GRANULARITY,
                    "subscribe": 1,
                }))
                async for raw in ws:
                    data = json.loads(raw)
                    if data.get("msg_type") == "ping":
                        continue
                    if "error" in data:
                        print("Deriv error:", data["error"])
                        continue
                    if "candles" in data:
                        candles.clear()
                        for c in data["candles"]:
                            candles.append({
                                "t": c["epoch"], "o": float(c["open"]),
                                "h": float(c["high"]), "l": float(c["low"]), "c": float(c["close"]),
                            })
                        if candles:
                            process_bar(candles[-1])
                    elif "ohlc" in data:
                        d = data["ohlc"]
                        bar = {
                            "t": d["open_time"], "o": float(d["open"]),
                            "h": float(d["high"]), "l": float(d["low"]), "c": float(d["close"]),
                        }
                        if candles and candles[-1]["t"] == bar["t"]:
                            candles[-1] = bar
                        else:
                            candles.append(bar)
                            if len(candles) > 100:
                                candles.pop(0)
                        process_bar(bar)
        except Exception as exc:
            print("Connection dropped, retrying in 5s:", exc)
            await asyncio.sleep(5)


if __name__ == "__main__":
    asyncio.run(run_bot())