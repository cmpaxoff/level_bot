import json
import os
import time
import urllib.parse
import urllib.request

# ---------- ВАШИ РЫНКИ (можно менять) ----------
# src: binance или yahoo; tickers: пробуются по очереди; scale: размер зон
# относительно крипты (у форекса движения меньше, поэтому зоны уже)
MARKETS = [
    {"label": "₿ BTC/USDT",      "src": "binance", "tickers": ["BTCUSDT"],            "scale": 1.0},
    {"label": "🥇 Золото XAU/USD", "src": "yahoo",   "tickers": ["XAUUSD=X", "GC=F"],   "scale": 0.5},
    {"label": "💶 EUR/USD",      "src": "yahoo",   "tickers": ["EURUSD=X"],           "scale": 0.2},
    {"label": "💷 GBP/USD",      "src": "yahoo",   "tickers": ["GBPUSD=X"],           "scale": 0.2},
    {"label": "💴 USD/JPY",      "src": "yahoo",   "tickers": ["USDJPY=X"],           "scale": 0.2},
]
TIMEFRAMES = ["1m", "5m", "15m"]

# ---------- настройки ----------
BINANCE = "https://data-api.binance.vision"
YRANGE = {"1m": "5d", "5m": "10d", "15m": "30d"}
CANDLES = 1000
PIVOT_K = 5
MIN_TOUCHES = 3
LOOKAHEAD = 20
MIN_EVENTS = 10
MAX_DIST = 0.03       # показываем зоны не дальше 3% (умножается на scale)
ALERT_DIST = 0.4      # % от цены для оповещения (умножается на scale)
ALERT_REL = 60        # мин. надёжность для оповещения
PER_MARKET = 3        # сколько зон показывать на рынок
STALE_SEC = 3600      # данные старше часа = рынок закрыт

PARAMS = {
    "1m":  {"tol": 0.0015, "bounce": 0.0030, "brk": 0.0010},
    "5m":  {"tol": 0.0020, "bounce": 0.0040, "brk": 0.0015},
    "15m": {"tol": 0.0030, "bounce": 0.0060, "brk": 0.0020},
}
ERRORS = []


# ---------- логика уровней ----------
def find_pivots(high, low, k):
    prices = []
    for i in range(k, len(high) - k):
        if high[i] == max(high[i - k:i + k + 1]):
            prices.append(high[i])
        if low[i] == min(low[i - k:i + k + 1]):
            prices.append(low[i])
    return sorted(prices)


def cluster_zones(prices, tol, min_touches):
    groups, group = [], []
    for p in prices:
        if group and p > group[0] * (1 + tol):
            if len(group) >= min_touches:
                groups.append(group)
            group = []
        group.append(p)
    if len(group) >= min_touches:
        groups.append(group)
    out = []
    for g in groups:
        c = sum(g) / len(g)
        out.append({"center": c, "lo": c * (1 - tol / 2),
                    "hi": c * (1 + tol / 2), "pivots": len(g)})
    return out


def evaluate_zone(z, h, l, c, bounce, brk, lookahead):
    lo, hi = z["lo"], z["hi"]
    events = bounces = 0
    n = len(c)
    i = 1
    while i < n - 1:
        inside = l[i] <= hi and h[i] >= lo
        prev_inside = l[i - 1] <= hi and h[i - 1] >= lo
        if inside and not prev_inside:
            side = "support" if c[i - 1] > hi else "resistance"
            events += 1
            end = min(n, i + 1 + lookahead)
            j = i
            while j < end:
                if side == "support":
                    if c[j] < lo * (1 - brk):
                        break
                    if h[j] >= hi * (1 + bounce):
                        bounces += 1
                        break
                else:
                    if c[j] > hi * (1 + brk):
                        break
                    if l[j] <= lo * (1 - bounce):
                        bounces += 1
                        break
                j += 1
            i = max(j, i) + 1
        else:
            i += 1
    z["events"] = events
    z["reliability"] = (bounces / events * 100) if events else 0.0
    return z


def scan_series(h, l, c, tf, scale):
    p = PARAMS[tf]
    tol, bounce, brk = p["tol"] * scale, p["bounce"] * scale, p["brk"] * scale
    zones = cluster_zones(find_pivots(h, l, PIVOT_K), tol, MIN_TOUCHES)
    price = c[-1]
    result = []
    for z in zones:
        if abs(z["center"] - price) / price > MAX_DIST * scale:
            continue
        evaluate_zone(z, h, l, c, bounce, brk, LOOKAHEAD)
        z["support"] = z["center"] < price
        z["dist_pct"] = (z["center"] - price) / price * 100
        z["tf"] = tf
        z["price"] = price
        result.append(z)
    return result


# ---------- данные ----------
def http_json(url, data=None, timeout=40, headers=None):
    req = urllib.request.Request(url, data=data, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def fetch_binance(ticker, tf):
    url = "%s/api/v3/klines?symbol=%s&interval=%s&limit=%d" % (BINANCE, ticker, tf, CANDLES)
    rows = http_json(url)
    h = [float(r[2]) for r in rows]
    l = [float(r[3]) for r in rows]
    c = [float(r[4]) for r in rows]
    return h, l, c, rows[-1][0] / 1000.0


def fetch_yahoo(ticker, tf):
    url = "https://query1.finance.yahoo.com/v8/finance/chart/%s?interval=%s&range=%s" % (
        urllib.parse.quote(ticker, safe=""), tf, YRANGE[tf])
    data = http_json(url, headers={"User-Agent": "Mozilla/5.0"})
    res = data["chart"]["result"][0]
    ts = res["timestamp"]
    q = res["indicators"]["quote"][0]
    h, l, c, t = [], [], [], []
    for i in range(len(ts)):
        if q["high"][i] is None or q["low"][i] is None or q["close"][i] is None:
            continue
        h.append(q["high"][i])
        l.append(q["low"][i])
        c.append(q["close"][i])
        t.append(ts[i])
    h, l, c = h[-CANDLES:], l[-CANDLES:], c[-CANDLES:]
    return h, l, c, t[-1]


def get_candles(m, tf):
    last_err = None
    for ticker in m["tickers"]:
        try:
            fn = fetch_binance if m["src"] == "binance" else fetch_yahoo
            h, l, c, ts = fn(ticker, tf)
            if len(c) >= 200:
                return ticker, h, l, c, ts
            last_err = "мало свечей"
        except Exception as e:
            last_err = "%s %s: %s" % (ticker, tf, e)
    raise RuntimeError(last_err)


def scan_market(m):
    out = {"label": m["label"], "zones": [], "closed": False, "price": None, "ticker": None}
    for tf in TIMEFRAMES:
        try:
            ticker, h, l, c, ts = get_candles(m, tf)
        except Exception as e:
            ERRORS.append(str(e))
            continue
        if time.time() - ts > STALE_SEC:
            out["closed"] = True
            return out
        out["ticker"], out["price"] = ticker, c[-1]
        for z in scan_series(h, l, c, tf, m["scale"]):
            if z["events"] >= MIN_EVENTS:
                z["scale"] = m["scale"]
                out["zones"].append(z)
    out["zones"].sort(key=lambda z: (z["reliability"], z["events"]), reverse=True)
    return out


# ---------- оформление ----------
def fmt(p):
    if p < 10:
        return "%.5f" % p
    if p < 200:
        return "%.3f" % p
    return "%.2f" % p


def badge(rel):
    if rel >= 75:
        return "🔥 сильная"
    if rel >= 60:
        return "✅ хорошая"
    return "⚠️ слабая"


def zone_text(z):
    if z["support"]:
        head = "🟢 Поддержка %s" % fmt(z["center"])
        hint = "⬆️ возможен отскок вверх"
    else:
        head = "🔴 Сопротивление %s" % fmt(z["center"])
        hint = "⬇️ возможен отскок вниз"
    return "%s (%+.2f%%) · %s\n   %s\n   📊 подходов %d · отскок %d%% · %s" % (
        head, z["dist_pct"], z["tf"], hint, z["events"],
        round(z["reliability"]), badge(z["reliability"]))


def market_block(r, zones):
    lines = ["━━━━━━━━━━", "%s · цена %s" % (r["label"], fmt(r["price"]))]
    if r["ticker"] and r["ticker"] == "GC=F":
        lines.append("ℹ️ данные фьючерса GC=F, цена может чуть отличаться от вашего брокера")
    if not zones:
        lines.append("— сильных зон рядом нет")
    for z in zones[:PER_MARKET]:
        lines.append(zone_text(z))
    return "\n".join(lines)


def build_report(results):
    parts = ["📡 Сканер уровней"]
    closed = [r["label"] for r in results if r["closed"]]
    for r in results:
        if not r["closed"] and r["price"] is not None:
            parts.append(market_block(r, r["zones"]))
    if closed:
        parts.append("😴 Рынок закрыт: " + ", ".join(closed))
    parts.append("ℹ️ Процент посчитан по истории, это не прогноз и не совет по сделкам.")
    return "\n\n".join(parts)


def build_alert(results, markets):
    scale = {m["label"]: m["scale"] for m in markets}
    parts = []
    for r in results:
        if r["closed"] or r["price"] is None:
            continue
        near = [z for z in r["zones"]
                if abs(z["dist_pct"]) <= ALERT_DIST * scale[r["label"]]
                and z["reliability"] >= ALERT_REL]
        if near:
            parts.append(market_block(r, near))
    if not parts:
        return None
    return "\n\n".join(["🔔 Цена рядом с сильной зоной"] + parts +
                       ["ℹ️ Процент по истории, это не прогноз."])


# ---------- Telegram ----------
def tg_send(token, chat_id, text):
    url = "https://api.telegram.org/bot%s/sendMessage" % token
    for i in range(0, len(text), 3800):
        data = urllib.parse.urlencode({"chat_id": chat_id, "text": text[i:i + 3800]}).encode()
        http_json(url, data=data, timeout=60)


def main():
    token = os.environ["TG_TOKEN"]
    chat_id = os.environ["TG_CHAT_ID"]
    force = os.environ.get("FORCE") == "1"
    results = [scan_market(m) for m in MARKETS]
    print("ошибок запросов:", len(ERRORS))
    if force:
        text = build_report(results)
        if ERRORS:
            text += "\n\n⚠️ Ошибок запросов: %d. Первая: %s" % (len(ERRORS), ERRORS[0])
        tg_send(token, chat_id, text)
        return
    text = build_alert(results, MARKETS)
    if text:
        tg_send(token, chat_id, text)


if __name__ == "__main__":
    main()
