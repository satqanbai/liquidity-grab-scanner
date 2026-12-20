"""
Liquidity Grab / Swing Failure Pattern (SFP) scanner
- Educational alert-only tool; does NOT place trades.
- Scans USDT linear perpetuals on Bybit, using 1-hour closed candles.
- Approximation of TradingView "Liquidity Grab - Milana Trades":
  * Swing window = 5 bars left + 5 bars right (confirmed pivot)
  * Bearish SFP / upper sweep: candle high takes prior swing high,
    then candle closes back below that swing high -> red X.
  * Bullish SFP / lower sweep: candle low takes prior swing low,
    then candle closes back above that swing low -> green X.
- The original TradingView script is protected, so this is a separately
  written approximation, not a copy of its proprietary source.
"""

import os
import time
import json
from pathlib import Path
from datetime import datetime, timezone

import ccxt

# ---------------- CONFIG ----------------
EXCHANGE_ID = "bybit"
TIMEFRAME = "1h"
SWING_LENGTH = 5
SCAN_TOP_N = 200          # 100-500 can be selected
OHLCV_LIMIT = 100
LOOP_SLEEP_SECONDS = 60
MIN_24H_QUOTE_VOLUME = 1_000_000  # filter thin markets; USD/USDT approx

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "PUT_BOT_TOKEN_HERE")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "PUT_CHAT_ID_HERE")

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
    if TELEGRAM_BOT_TOKEN == "PUT_BOT_TOKEN_HERE" or TELEGRAM_CHAT_ID == "PUT_CHAT_ID_HERE":
        print("\\n[TELEGRAM NOT CONFIGURED - signal printed locally]\\n" + message)
        return

    import requests
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    response = requests.post(
        url,
        data={"chat_id": TELEGRAM_CHAT_ID, "text": message},
        timeout=20,
    )
    response.raise_for_status()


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
    """
    candles: [timestamp, open, high, low, close, volume]
    Last candle should be the latest CLOSED candle.
    Returns a signal dict or None.
    """
    if len(candles) < strength * 2 + 10:
        return None

    signal_index = len(candles) - 1
    signal_candle = candles[signal_index]
    # Only pivots that were fully confirmed before the signal candle:
    last_confirmable_pivot = signal_index - strength - 1

    latest_high = None
    latest_low = None

    for i in range(strength, last_confirmable_pivot + 1):
        if is_pivot_high(candles, i, strength):
            latest_high = (i, candles[i][2])
        if is_pivot_low(candles, i, strength):
            latest_low = (i, candles[i][3])

    _, _, high, low, close, _ = signal_candle

    # Upper liquidity sweep -> bearish / red X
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

    # Lower liquidity sweep -> bullish / green X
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
    exchange_class = getattr(ccxt, EXCHANGE_ID)
    exchange = exchange_class({
        "enableRateLimit": True,
        "options": {"defaultType": "swap"},
    })
    exchange.load_markets()
    return exchange


def get_top_usdt_perpetuals(exchange):
    markets = exchange.markets
    candidates = [
        symbol for symbol, market in markets.items()
        if market.get("swap")
        and market.get("linear")
        and market.get("quote") == "USDT"
        and market.get("active", True)
    ]

    tickers = exchange.fetch_tickers(candidates)
    ranked = []
    for symbol in candidates:
        ticker = tickers.get(symbol, {})
        quote_volume = ticker.get("quoteVolume")
        if quote_volume is None:
            base_volume = ticker.get("baseVolume") or 0
            last = ticker.get("last") or 0
            quote_volume = base_volume * last
        if quote_volume >= MIN_24H_QUOTE_VOLUME:
            ranked.append((symbol, quote_volume))

    ranked.sort(key=lambda item: item[1], reverse=True)
    return [symbol for symbol, _ in ranked[:SCAN_TOP_N]]


def main():
    exchange = make_exchange()
    sent = load_sent()
    print(f"GitHub Actions scan: {EXCHANGE_ID} {TIMEFRAME}; top {SCAN_TOP_N} USDT perpetuals")
    print("Signals only; no orders are placed.")

    while True:
        cycle_start = time.time()
        try:
            symbols = get_top_usdt_perpetuals(exchange)
            print(f"Scanning {len(symbols)} markets at {datetime.now().strftime('%H:%M:%S')}")

            for symbol in symbols:
                try:
                    raw = exchange.fetch_ohlcv(symbol, timeframe=TIMEFRAME, limit=OHLCV_LIMIT)
                    if len(raw) < 20:
                        continue

                    # Most exchanges include the currently-forming candle last.
                    # Remove it and analyze only the most recent closed candle.
                    closed = raw[:-1]
                    signal = find_latest_sfp(closed, SWING_LENGTH)
                    if not signal:
                        continue

                    candle_key = f"{symbol}|{TIMEFRAME}|{signal['candle_time']}|{signal['type']}"
                    if candle_key in sent:
                        continue

                    message = (
                        f"{signal['emoji']} LIQUIDITY GRAB / X SIGNAL\\n\\n"
                        f"Symbol: {symbol}\\n"
                        f"Timeframe: {TIMEFRAME}\\n"
                        f"Signal: {signal['type']}\\n"
                        f"Closed candle: {utc_text(signal['candle_time'])}\\n"
                        f"Close price: {signal['price']}\\n"
                        f"Swept swing level: {signal['level']}\\n\\n"
                        f"Rule: wick crossed swing level, candle closed back across it.\\n"
                        f"Scanner approximation; not the protected TradingView source."
                    )
                    telegram_send(message)
                    sent[candle_key] = signal['candle_time']
                    save_sent(sent)
                    print(f"ALERT: {symbol} {signal['type']} at {signal['price']}")

                except ccxt.RateLimitExceeded:
                    print("Rate limit reached; waiting 10 seconds.")
                    time.sleep(10)
                except ccxt.NetworkError as e:
                    print(f"Network issue for {symbol}: {e}")
                except ccxt.ExchangeError as e:
                    print(f"Exchange issue for {symbol}: {e}")
                except Exception as e:
                    print(f"Error on {symbol}: {e}")

                time.sleep(exchange.rateLimit / 1000)

        except Exception as e:
            print(f"Scanner cycle error: {e}")

        elapsed = time.time() - cycle_start
        print(f"Cycle complete in {elapsed:.1f}s. Sleeping {LOOP_SLEEP_SECONDS}s.")
        time.sleep(LOOP_SLEEP_SECONDS)


if __name__ == "__main__":
    main()
