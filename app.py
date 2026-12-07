import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone

import requests
from flask import Flask, jsonify, render_template, request, send_from_directory

app = Flask(__name__)

# ----------------------------------------------------------------------------
# Settings
# ----------------------------------------------------------------------------
GRAMS_PER_TROY_OUNCE = 31.1034768
GRAMS_PER_MITHQAL = 5

# Iraqi market rate used to turn the international gold price into dinars.
# Change it to match your local market, or set it when you start the app:
#   USD_IQD_RATE=1520 python app.py
USD_IQD_RATE = float(os.environ.get("USD_IQD_RATE", 1650))

# If you know today's local 21K mithqal price, you can force it:
#   MANUAL_PRICE_21K_MITHQAL=895000 python app.py
MANUAL_PRICE = os.environ.get("MANUAL_PRICE_21K_MITHQAL")

ROUND_TO = 5000          # local prices move in steps of 5,000 IQD
CACHE_SECONDS = 60
REQUEST_TIMEOUT = 8
HEADERS = {"User-Agent": "Mozilla/5.0 (GoldCalculator/3.0)"}

BAGHDAD_TZ = timezone(timedelta(hours=3))  # Iraq has no daylight saving time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
HISTORY_FILE = os.path.join(DATA_DIR, "history.json")

# Starting history so the chart is not empty: (date, close, low, high).
# Low/high are only known for two days (from the app screenshots); for the other
# days they are estimated from the open and close. Real values replace this
# as the site runs.
_SEED_ROWS = [
    ("2026-11-27", 875000, None, None),
    ("2026-11-28", 880000, None, None),
    ("2026-11-29", 880000, None, None),
    ("2026-11-30", 880000, None, None),
    ("2026-12-01", 875000, None, None),
    ("2026-12-02", 875000, 870000, None),
    ("2026-12-03", 895000, None, 905000),
    ("2026-12-04", 895000, None, None),
]

_lock = threading.RLock()
_cache = {"ounce": None, "ts": 0.0}


def build_seed():
    seed, prev = {}, None
    for day, close, low, high in _SEED_ROWS:
        open_ = prev if prev is not None else close
        seed[day] = {
            "open": open_,
            "high": max(high or close, open_, close),
            "low": min(low or close, open_, close),
            "close": close,
        }
        prev = close
    return seed


# ----------------------------------------------------------------------------
# Gold price (international, USD per troy ounce)
# ----------------------------------------------------------------------------
def _from_gold_api():
    r = requests.get("https://api.gold-api.com/price/XAU",
                     headers=HEADERS, timeout=REQUEST_TIMEOUT)
    r.raise_for_status()
    return float(r.json()["price"])


def _from_goldprice_org():
    r = requests.get("https://data-asg.goldprice.org/dbXRates/USD",
                     headers=HEADERS, timeout=REQUEST_TIMEOUT)
    r.raise_for_status()
    return float(r.json()["items"][0]["xauPrice"])


def get_ounce_price():
    now = time.time()
    if _cache["ounce"] and now - _cache["ts"] < CACHE_SECONDS:
        return _cache["ounce"]
    for fetcher in (_from_gold_api, _from_goldprice_org):
        try:
            price = fetcher()
            if price > 0:
                _cache.update(ounce=price, ts=now)
                return price
        except (requests.RequestException, KeyError, IndexError, ValueError, TypeError):
            continue
    return _cache["ounce"]  # stale value or None


# ----------------------------------------------------------------------------
# History storage: one entry per day with open / high / low / close
# ----------------------------------------------------------------------------
def today_str():
    return datetime.now(BAGHDAD_TZ).strftime("%Y-%m-%d")


def _normalize(entry):
    """Older files stored a single number per day; upgrade it."""
    if isinstance(entry, (int, float)):
        p = int(entry)
        return {"open": p, "high": p, "low": p, "close": p}
    return entry


def _write(history):
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(HISTORY_FILE, "w") as f:
        json.dump(dict(sorted(history.items())), f, indent=2)


def load_history():
    with _lock:
        try:
            with open(HISTORY_FILE) as f:
                data = json.load(f)
            return {d: _normalize(v) for d, v in data.items()}
        except (OSError, json.JSONDecodeError):
            seed = build_seed()
            _write(seed)
            return seed


def record_price(price):
    """Update today's open / high / low / close with the latest price."""
    with _lock:
        history = load_history()
        day = today_str()
        e = history.get(day)
        if e:
            new = {"open": e["open"], "high": max(e["high"], price),
                   "low": min(e["low"], price), "close": price}
        else:
            prev = history[sorted(history)[-1]]["close"] if history else price
            new = {"open": prev, "high": max(prev, price), "low": min(prev, price), "close": price}
        if e != new:
            history[day] = new
            _write(history)


# ----------------------------------------------------------------------------
# Local price: 21K mithqal in IQD (buying price = selling price)
# ----------------------------------------------------------------------------
def current_price_21k_mithqal():
    """Return (price_iqd, source) where source is manual / live / saved."""
    if MANUAL_PRICE:
        price = int(float(MANUAL_PRICE))
        record_price(price)
        return price, "manual"

    ounce = get_ounce_price()
    if ounce:
        gram_24k_usd = ounce / GRAMS_PER_TROY_OUNCE
        mithqal_21k_iqd = gram_24k_usd * (21 / 24) * GRAMS_PER_MITHQAL * USD_IQD_RATE
        price = int(round(mithqal_21k_iqd / ROUND_TO) * ROUND_TO)
        record_price(price)
        return price, "live"

    history = load_history()
    return history[sorted(history)[-1]]["close"], "saved"


def price_payload():
    price, source = current_price_21k_mithqal()
    history = load_history()
    day = today_str()

    today = None
    if day in history:
        entry = history[day]
        earlier = [d for d in sorted(history) if d < day]
        prev_close = history[earlier[-1]]["close"] if earlier else None
        today = {
            "open": entry["open"],
            "high": entry["high"],
            "low": entry["low"],
            "prev_close": prev_close,
            "change": (entry["close"] - prev_close) if prev_close is not None else None,
        }

    return {
        "price": price,                       # 21K mithqal, IQD (buy = sell)
        "price_per_gram": price / GRAMS_PER_MITHQAL,
        "source": source,
        "usd_iq_rate": USD_IQD_RATE,
        "updated": datetime.now(BAGHDAD_TZ).strftime("%I:%M %p").lstrip("0"),
        "today": today,
    }


# ----------------------------------------------------------------------------
# Routes
# ----------------------------------------------------------------------------
@app.route("/")
def index():
    return render_template("index.html", p=price_payload())


@app.route("/api/price")
def api_price():
    return jsonify(price_payload())


@app.route("/api/history")
def api_history():
    days = request.args.get("days", default=7, type=int)
    days = days if days in (7, 30, 90, 365) else 7

    current_price_21k_mithqal()  # make sure today's price is stored
    history = load_history()
    dates = sorted(history)

    rows = []
    for i, d in enumerate(dates):
        e = history[d]
        prev = history[dates[i - 1]]["close"] if i > 0 else None
        rows.append({"date": d, "price": e["close"], "open": e["open"],
                     "high": e["high"], "low": e["low"],
                     "change": e["close"] - prev if prev is not None else None})

    cutoff = (datetime.now(BAGHDAD_TZ) - timedelta(days=days)).strftime("%Y-%m-%d")
    rows = [r for r in rows if r["date"] >= cutoff]

    stats = None
    if rows:
        closes = [r["price"] for r in rows]
        lo = min(rows, key=lambda r: r["low"])
        hi = max(rows, key=lambda r: r["high"])
        first, last = closes[0], closes[-1]
        stats = {
            "average": round(sum(closes) / len(closes)),
            "low": lo["low"], "low_date": lo["date"],
            "high": hi["high"], "high_date": hi["date"],
            "change": last - first,
            "change_pct": round((last - first) / first * 100, 1) if first else 0,
        }
    return jsonify({"days": days, "rows": rows, "stats": stats,
                    "updated": datetime.now(BAGHDAD_TZ).strftime("%I:%M %p")})


# ----------------------------------------------------------------------------
# Installable app (PWA) files
# ----------------------------------------------------------------------------
@app.route("/sw.js")
def service_worker():
    resp = send_from_directory(app.static_folder, "sw.js", mimetype="application/javascript")
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.route("/manifest.webmanifest")
def manifest():
    return send_from_directory(app.static_folder, "manifest.webmanifest",
                               mimetype="application/manifest+json")


# ----------------------------------------------------------------------------
# Background saver: records the price on a schedule, even when nobody visits
# ----------------------------------------------------------------------------
SAVE_EVERY_MINUTES = int(os.environ.get("SAVE_EVERY_MINUTES", 30))


def _save_once():
    try:
        current_price_21k_mithqal()  # fetches the price and records it in the history
    except Exception as exc:  # never let the saver thread die
        print("Background save failed:", exc)


def _background_loop():
    while True:
        _save_once()
        time.sleep(SAVE_EVERY_MINUTES * 60)


def start_background_saver():
    threading.Thread(target=_background_loop, daemon=True, name="price-saver").start()


if __name__ == "__main__":
    # With debug=True Flask runs two processes; only start the saver in the one that serves.
    if os.environ.get("WERKZEUG_RUN_MAIN") == "true":
        start_background_saver()
    app.run(debug=True)
