"""Liquidity Grab / Swing Failure Pattern (SFP) scanner - Binance USDT-M Futures.
Alert-only: does not place trades.
Scans the top USDT-quoted Binance USDT-M perpetual Futures markets by 24h quote volume on 1h
closed candles. This is an independent approximation, not the protected
TradingView indicator source.
"""

import os
import json
from pathlib import Path
from datetime import datetime, timezone

import ccxt
import io
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

# ---------------- CONFIG ----------------
TIMEFRAME = "1h"
SWING_LENGTH = 5
SCAN_TOP_N = 200
OHLCV_LIMIT = 100
MIN_24H_QUOTE_VOLUME = 1_000_000

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
STATE_FILE = Path("liquidity_grab_sent.json")
# ----------------------------------------


def utc_text(timestamp_ms):
    return datetime.fromtimestamp(timestamp_ms / 1000, tz=timezone.utc).strftime(
        "%Y-%m-%d %H:%M UTC"
    )


def load_sent():
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_sent(state):
    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")


def telegram_send(message):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        raise RuntimeError("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID GitHub secret")

    import requests
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    response = requests.post(
        url,
        data={"chat_id": TELEGRAM_CHAT_ID, "text": message},
        timeout=20,
    )
    response.raise_for_status()
    result = response.json()
    if not result.get("ok"):
        raise RuntimeError(f"Telegram API error: {result}")



def telegram_send_photo(exchange, symbol, candles, signal, caption):
    """Send a simple candlestick chart with swept level and signal marker."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        raise RuntimeError("Missing Telegram secrets")
    data = candles[-45:]
    fig, ax = plt.subplots(figsize=(10, 5.5))
    for i, candle in enumerate(data):
        _, op, hi, lo, cl, _ = candle
        color = "#16a34a" if cl >= op else "#dc2626"
        ax.vlines(i, lo, hi, color=color, linewidth=1.2)
        bottom, height = min(op, cl), abs(cl-op)
        ax.add_patch(plt.Rectangle((i-0.28, bottom), 0.56, max(height, (hi-lo)*0.008),
                                   facecolor=color, edgecolor=color, linewidth=0.8))
    level = signal["level"]
    ax.axhline(level, color="#f59e0b", linestyle="--", linewidth=1.5, label="Swept swing level")
    ax.scatter([len(data)-1], [signal["price"]], color="#2563eb", marker="X", s=90, zorder=5, label="Signal candle")
    ax.set_title(f"Binance Futures | {symbol} | {TIMEFRAME} | {signal['type']}")
    ax.set_ylabel("Price")
    ax.grid(alpha=0.2)
    ax.legend(loc="best")
    fig.tight_layout()
    image_bytes = io.BytesIO()
    fig.savefig(image_bytes, format="png", dpi=140)
    plt.close(fig)
    image_bytes.seek(0)
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto"
    import requests
    response = requests.post(url, data={"chat_id": TELEGRAM_CHAT_ID, "caption": caption[:1000]},
                            files={"photo": ("signal_chart.png", image_bytes, "image/png")}, timeout=35)
    response.raise_for_status()
    result = response.json()
    if not result.get("ok"):
        raise RuntimeError(f"Telegram API error: {result}")

def is_pivot_high(candles, index, strength):
    if index - strength < 0 or index + strength >= len(candles):
        return False
    price = candles[index][2]
    left = [candles[j][2] for j in range(index - strength, index)]
    right = [candles[j][2] for j in range(index + 1, index + strength + 1)]
    return price > max(left) and price >= max(right)


def is_pivot_low(candles, index, strength):
    if index - strength < 0 or index + strength >= len(candles):
        return False
    price = candles[index][3]
    left = [candles[j][3] for j in range(index - strength, index)]
    right = [candles[j][3] for j in range(index + 1, index + strength + 1)]
    return price < min(left) and price <= min(right)


def find_latest_sfp(candles, strength):
    if len(candles) < strength * 2 + 10:
        return None

    signal_index = len(candles) - 1
    signal_candle = candles[signal_index]
    last_confirmable_pivot = signal_index - strength - 1
    latest_high = None
    latest_low = None

    for i in range(strength, last_confirmable_pivot + 1):
        if is_pivot_high(candles, i, strength):
            latest_high = (i, candles[i][2])
        if is_pivot_low(candles, i, strength):
            latest_low = (i, candles[i][3])

    _, _, high, low, close, _ = signal_candle

    if latest_high is not None:
        pivot_i, swing_high = latest_high
        if high > swing_high and close < swing_high:
            return {
                "type": "BEARISH SFP / UPPER SWEEP",
                "emoji": "🔴",
                "level": swing_high,
                "price": close,
                "pivot_time": candles[pivot_i][0],
                "candle_time": signal_candle[0],
            }

    if latest_low is not None:
        pivot_i, swing_low = latest_low
        if low < swing_low and close > swing_low:
            return {
                "type": "BULLISH SFP / LOWER SWEEP",
                "emoji": "🟢",
                "level": swing_low,
                "price": close,
                "pivot_time": candles[pivot_i][0],
                "candle_time": signal_candle[0],
            }

    return None


def make_exchange():
    exchange = ccxt.binance({
        "enableRateLimit": True,
        "timeout": 20000,
        "options": {"defaultType": "future", "adjustForTimeDifference": True},
    })
    exchange.load_markets()
    return exchange


def get_top_usdt_futures(exchange):
    candidates = [
        symbol for symbol, market in exchange.markets.items()
        if market.get("swap")
        and market.get("linear")
        and market.get("quote") == "USDT"
        and market.get("active", True)
    ]
    tickers = exchange.fetch_tickers()
    ranked = []
    for symbol in candidates:
        ticker = tickers.get(symbol, {})
        quote_volume = ticker.get("quoteVolume")
        if quote_volume is None:
            base_volume = ticker.get("baseVolume") or 0
            last = ticker.get("last") or 0
            quote_volume = base_volume * last
        if quote_volume and quote_volume >= MIN_24H_QUOTE_VOLUME:
            ranked.append((symbol, quote_volume))

    ranked.sort(key=lambda item: item[1], reverse=True)
    return [symbol for symbol, _ in ranked[:SCAN_TOP_N]]


def main():
    exchange = make_exchange()
    sent = load_sent()
    symbols = get_top_usdt_futures(exchange)
    print(
        f"Binance USDT-M FUTURES scan: {TIMEFRAME}; top {SCAN_TOP_N} USDT perpetual pairs. "
        f"Eligible markets: {len(symbols)}"
    )
    print("Signals only; no orders are placed.")

    scanned = 0
    alerts = 0
    for symbol in symbols:
        try:
            raw = exchange.fetch_ohlcv(symbol, timeframe=TIMEFRAME, limit=OHLCV_LIMIT)
            if len(raw) < 20:
                continue

            # Exclude the currently-forming candle; analyze only closed candles.
            closed = raw[:-1]
            signal = find_latest_sfp(closed, SWING_LENGTH)
            scanned += 1
            if not signal:
                continue

            candle_key = f"{symbol}|{TIMEFRAME}|{signal['candle_time']}|{signal['type']}"
            if candle_key in sent:
                continue

            message = (
                f"{signal['emoji']} LIQUIDITY GRAB / X SIGNAL\n\n"
                f"Market: Binance USDT-M Futures\n"
                f"Symbol: {symbol}\n"
                f"Timeframe: {TIMEFRAME}\n"
                f"Signal: {signal['type']}\n"
                f"Closed candle: {utc_text(signal['candle_time'])}\n"
                f"Close price: {signal['price']}\n"
                f"Swept swing level: {signal['level']}\n\n"
                "Rule: wick crossed swing level, candle closed back across it.\n"
                "Independent scanner approximation; not the protected TradingView source."
            )
            telegram_send_photo(exchange, symbol, closed, signal, message)
            sent[candle_key] = signal["candle_time"]
            alerts += 1
            print(f"ALERT: {symbol} {signal['type']} at {signal['price']}")

        except ccxt.RateLimitExceeded as exc:
            print(f"Rate limit on {symbol}; stopping this run safely: {exc}")
            break
        except (ccxt.NetworkError, ccxt.ExchangeError) as exc:
            print(f"Exchange/network issue for {symbol}: {exc}")
        except Exception as exc:
            print(f"Error on {symbol}: {exc}")

    save_sent(sent)
    print(f"Finished. Scanned: {scanned}; new alerts sent: {alerts}.")


if __name__ == "__main__":
    main()
