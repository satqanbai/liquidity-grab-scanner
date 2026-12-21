
import os
import json
import time
from pathlib import Path

import ccxt
import requests
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle

TIMEFRAME = "1h"
CANDLE_LIMIT = 100
PIVOT_STRENGTH = 5
TOP_MARKETS = 300
STATE_FILE = Path("okx_sfp_sent.json")

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()


def load_state():
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")


def get_common_markets(okx, binance):
    print("Loading OKX markets...")
    okx.load_markets()

    print("Loading Binance Futures markets...")
    binance.load_markets()

    okx_symbols = {
        m["base"]
        for m in okx.markets.values()
        if m.get("active")
        and m.get("swap")
        and m.get("linear")
        and m.get("quote") == "USDT"
        and m.get("settle") == "USDT"
    }

    binance_symbols = {
        m["base"]
        for m in binance.markets.values()
        if m.get("active")
        and m.get("swap")
        and m.get("linear")
        and m.get("quote") == "USDT"
        and m.get("settle") == "USDT"
    }

    common = okx_symbols.intersection(binance_symbols)

    if not common:
        raise RuntimeError("No common USDT perpetual markets found.")

    print(f"OKX USDT swaps: {len(okx_symbols)}")
    print(f"Binance USDT futures: {len(binance_symbols)}")
    print(f"Common markets: {len(common)}")

    return common


def find_signal(candles):
    data = candles[:-1]

    if len(data) < PIVOT_STRENGTH * 2 + 10:
        return None

    signal_candle = data[-1]
    history = data[:-1]

    pivot_high = None
    pivot_low = None

    for i in range(PIVOT_STRENGTH, len(history) - PIVOT_STRENGTH):
        left = history[i-PIVOT_STRENGTH:i]
        right = history[i+1:i+1+PIVOT_STRENGTH]

        h = history[i][2]
        l = history[i][3]

        if h > max(x[2] for x in left + right):
            pivot_high = h

        if l < min(x[3] for x in left + right):
            pivot_low = l

    high = signal_candle[2]
    low = signal_candle[3]
    close = signal_candle[4]

    if pivot_high is not None and high > pivot_high and close < pivot_high:
        return {
            "side": "BEARISH SFP",
            "level": pivot_high,
            "candle": signal_candle
        }

    if pivot_low is not None and low < pivot_low and close > pivot_low:
        return {
            "side": "BULLISH SFP",
            "level": pivot_low,
            "candle": signal_candle
        }

    return None


def make_chart(symbol, candles, signal):
    rows = candles[-45:]
    fig, ax = plt.subplots(figsize=(12, 6))

    for i, c in enumerate(rows):
        o, h, l, close = c[1], c[2], c[3], c[4]
        color = "#168a55" if close >= o else "#d64b4b"

        ax.plot([i, i], [l, h], color=color, linewidth=1)

        body_low = min(o, close)
        body_height = max(abs(close - o), abs(close) * 0.000001)

        ax.add_patch(
            Rectangle(
                (i - 0.3, body_low),
                0.6,
                body_height,
                facecolor=color,
                edgecolor=color
            )
        )

    ax.axhline(
        signal["level"],
        color="#f39c12",
        linestyle="--",
        linewidth=1.5,
        label="Swept pivot level"
    )

    ax.set_title(f"OKX Futures | {symbol} | {TIMEFRAME} | {signal['side']}")
    ax.set_ylabel("Price")
    ax.set_xlabel("Recent closed candles")
    ax.grid(alpha=0.2)
    ax.legend()
    fig.tight_layout()

    path = "/tmp/okx_sfp_chart.png"
    fig.savefig(path, dpi=130)
    plt.close(fig)

    return path


def send_alert(symbol, signal, chart_path):
    candle = signal["candle"]

    caption = (
        f"OKX + BINANCE COMMON FUTURES\n"
        f"Symbol: {symbol}\n"
        f"Timeframe: {TIMEFRAME}\n"
        f"Signal: {signal['side']}\n"
        f"Swept level: {signal['level']}\n"
        f"OKX closed price: {candle[4]}\n"
        f"Alert only — no order placed."
    )

    if not BOT_TOKEN or not CHAT_ID:
        print(caption)
        return

    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto"

    with open(chart_path, "rb") as photo:
        response = requests.post(
            url,
            data={"chat_id": CHAT_ID, "caption": caption},
            files={"photo": photo},
            timeout=30
        )

    response.raise_for_status()

    if not response.json().get("ok"):
        raise RuntimeError("Telegram API error")


def main():
    print("Starting OKX + Binance Futures scanner...")

    okx = ccxt.okx({
        "enableRateLimit": True,
        "options": {"defaultType": "swap"}
    })

    binance = ccxt.binanceusdm({
        "enableRateLimit": True
    })

    common = get_common_markets(okx, binance)

    markets = [
        m for m in okx.markets.values()
        if m.get("base") in common
        and m.get("active")
        and m.get("swap")
        and m.get("linear")
        and m.get("quote") == "USDT"
        and m.get("settle") == "USDT"
    ]

    try:
        tickers = okx.fetch_tickers()

        markets.sort(
            key=lambda m: float(
                tickers.get(m["symbol"], {}).get("quoteVolume") or 0
            ),
            reverse=True
        )
    except Exception as exc:
        print(f"Volume sorting unavailable: {exc}")

    markets = markets[:TOP_MARKETS]

    print(f"Scanning {len(markets)} common markets.")

    state = load_state()
    errors = 0
    alerts = 0

    for index, market in enumerate(markets, start=1):
        symbol = market["symbol"]

        try:
            candles = okx.fetch_ohlcv(
                symbol,
                timeframe=TIMEFRAME,
                limit=CANDLE_LIMIT
            )

            signal = find_signal(candles)

            if signal:
                candle_time = int(signal["candle"][0])
                key = f"{symbol}|{TIMEFRAME}|{signal['side']}|{candle_time}"

                if not state.get(key):
                    chart = make_chart(symbol, candles, signal)
                    send_alert(symbol, signal, chart)

                    state[key] = True
                    save_state(state)

                    alerts += 1
                    print(f"ALERT: {symbol} {signal['side']}")

                else:
                    print(f"{symbol}: duplicate skipped")

            else:
                print(f"{index}/{len(markets)} {symbol}: no signal")

        except Exception as exc:
            errors += 1
            print(f"{symbol}: ERROR {exc}")

        time.sleep(0.15)

    print(
        f"Finished. Markets={len(markets)}, "
        f"alerts={alerts}, errors={errors}"
    )


if __name__ == "__main__":
    main()
