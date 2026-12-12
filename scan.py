import json
import math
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
COOLDOWN = 4 * 3600   # одну и ту же зону не повторяем 4 часа
STATE_FILE = "state.json"
KEYBOARD = {"keyboard": [[{"text": "📊 Отчёт"}, {"text": "⏰ Будильник"}]],
            "resize_keyboard": True, "is_persistent": True}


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


def trend_of(c, scale):
    if len(c) < 60:
        return "flat"
    fast = sum(c[-20:]) / 20
    slow = sum(c[-50:]) / 50
    d = (fast - slow) / slow
    if d > 0.0005 * scale:
        return "up"
    if d < -0.0005 * scale:
        return "down"
    return "flat"


def forecast_text(r):
    sup = sorted([z for z in r["zones"] if z["support"]], key=lambda z: abs(z["dist_pct"]))
    res = sorted([z for z in r["zones"] if not z["support"]], key=lambda z: abs(z["dist_pct"]))
    cands = sup[:1] + res[:1]
    tr = {"up": "↗️ тренд вверх", "down": "↘️ тренд вниз", "flat": "➡️ боковик"}[r.get("trend", "flat")]
    lines = ["🔮 Сценарий (не прогноз): " + tr]
    if not cands:
        lines.append("Рядом нет сильных зон, перекоса нет.")
        return "\n".join(lines)
    near = min(cands, key=lambda z: abs(z["dist_pct"]))
    if near["reliability"] < ALERT_REL:
        lines.append("Ближайшая зона слабая, явного перекоса нет.")
        return "\n".join(lines)
    if near["support"]:
        lines.append("Ближе поддержка %s: ждём отскок вверх. Закрепление ниже %s отменяет сценарий." % (
            fmt(near["center"]), fmt(near["lo"])))
        if r.get("trend") == "up":
            lines.append("Тренд согласуется со сценарием.")
        elif r.get("trend") == "down":
            lines.append("Тренд против сценария, риск выше.")
    else:
        lines.append("Ближе сопротивление %s: ждём отскок вниз. Закрепление выше %s отменяет сценарий." % (
            fmt(near["center"]), fmt(near["hi"])))
        if r.get("trend") == "down":
            lines.append("Тренд согласуется со сценарием.")
        elif r.get("trend") == "up":
            lines.append("Тренд против сценария, риск выше.")
    return "\n".join(lines)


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
        if tf == "15m":
            out["trend"] = trend_of(c, m["scale"])
        for z in scan_series(h, l, c, tf, m["scale"]):
            if z["events"] >= MIN_EVENTS:
                z["scale"] = m["scale"]
                out["zones"].append(z)
    out["zones"].sort(key=lambda z: (z["reliability"], z["events"]), reverse=True)
    if out["price"] is not None:
        out["fc"] = forecast_text(out)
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
    if r.get("fc"):
        lines.append(r["fc"])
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


# ---------- состояние (хранится между запусками) ----------
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, separators=(",", ":"))


def zone_key(label, z, scale):
    side = "s" if z["support"] else "r"
    return "%s|%s|%d" % (label, side, round(math.log(z["center"]) / (0.002 * scale)))


def update_zones(state, results, markets, now):
    scale = {m["label"]: m["scale"] for m in markets}
    zones = state.setdefault("zones", {})
    snap = state.setdefault("snap", {})
    fc = state.setdefault("fc", {})
    state["order"] = [m["label"] for m in markets]
    for r in results:
        lab = r["label"]
        if r["closed"]:
            snap[lab] = {"closed": True}
            fc.pop(lab, None)
            continue
        if r["price"] is None:
            continue
        keys = {}
        for z in r["zones"]:
            k = zone_key(lab, z, scale[lab])
            keys[k] = 1 if z["support"] else 0
            zones[k] = {"m": lab, "s": keys[k], "t": now}
        s = sum(keys.values())
        snap[lab] = {"closed": False, "s": s, "r": len(keys) - s}
        if r.get("fc"):
            fc[lab] = r["fc"]


def pick_alerts(state, results, markets, now):
    scale = {m["label"]: m["scale"] for m in markets}
    sent = state.setdefault("sent", {})
    events = state.setdefault("events", [])
    out = []
    for r in results:
        if r["closed"] or r["price"] is None:
            continue
        lab = r["label"]
        chosen = []
        for z in r["zones"]:
            if abs(z["dist_pct"]) > ALERT_DIST * scale[lab] or z["reliability"] < ALERT_REL:
                continue
            k = zone_key(lab, z, scale[lab])
            if now - sent.get(k, 0) < COOLDOWN:
                continue
            sent[k] = now
            events.append({"t": now, "m": lab, "s": 1 if z["support"] else 0})
            chosen.append(z)
        if chosen:
            out.append((r, chosen))
    return out


def prune_state(state, now):
    state["runs"] = [t for t in state.get("runs", []) if now - t < 26 * 3600]
    state["events"] = [e for e in state.get("events", []) if now - e["t"] < 86400]
    state["zones"] = {k: v for k, v in state.get("zones", {}).items() if now - v["t"] < 86400}
    state["sent"] = {k: t for k, t in state.get("sent", {}).items() if now - t < 2 * COOLDOWN}


# ---------- тексты ----------
def ago(sec):
    sec = int(max(sec, 0))
    if sec < 90:
        return "меньше минуты"
    if sec < 5400:
        return "%d мин" % round(sec / 60)
    return "%.1f ч" % (sec / 3600)


def build_alert(pairs):
    parts = ["🔔 Цена рядом с сильной зоной"]
    for r, zones in pairs:
        parts.append(market_block(r, zones))
    parts.append("ℹ️ Процент по истории, это не прогноз.")
    return "\n\n".join(parts)


def build_stats(state, markets, now):
    zones = state.get("zones", {})
    events = state.get("events", [])
    snap = state.get("snap", {})
    parts = ["📊 Отчёт за последние 24 часа",
             "Данные копятся уже %s (старше 24 ч удаляются)" % ago(now - state.get("since", now))]
    best, best_n, best_z = None, 0, 0
    for m in markets:
        lab = m["label"]
        z24 = [v for v in zones.values() if v["m"] == lab and now - v["t"] <= 86400]
        s24 = sum(v["s"] for v in z24)
        e24 = [e for e in events if e["m"] == lab and now - e["t"] <= 86400]
        es = sum(e["s"] for e in e24)
        lines = ["━━━━━━━━━━", lab]
        sn = snap.get(lab)
        if sn and sn.get("closed"):
            lines.append("😴 сейчас рынок закрыт")
        elif sn:
            lines.append("Сейчас рядом: 🟢 %d поддержек · 🔴 %d сопротивлений" % (sn["s"], sn["r"]))
        lines.append("За 24 ч сильных зон: 🟢 %d поддержек · 🔴 %d сопротивлений" % (s24, len(z24) - s24))
        lines.append("Цена подходила к зонам: %d раз (🟢 %d · 🔴 %d)" % (
            len(e24), es, len(e24) - es))
        if state.get("fc", {}).get(lab):
            lines.append(state["fc"][lab])
        parts.append("\n".join(lines))
        if (len(e24), len(z24)) > (best_n, best_z):
            best, best_n, best_z = lab, len(e24), len(z24)
    if best:
        parts.append("🏆 Самый активный: %s (подходов %d, зон %d)" % (best, best_n, best_z))
    else:
        parts.append("🏆 Самый активный: пока нет данных")
    return "\n\n".join(parts)


def build_alive(state, now, msg_time):
    runs = state.get("runs", [])
    prev = runs[-2] if len(runs) > 1 else None
    runs24 = len([t for t in runs if now - t <= 86400])
    lines = ["⏰ Бот работает ✅",
             "Ваша кнопка обработана через %s после нажатия" % ago(now - msg_time),
             "Предыдущая проверка рынков была %s назад" % (ago(now - prev) if prev else "— (это первый запуск)"),
             "Запусков за 24 ч: %d (в норме около 96)" % runs24,
             "",
             "Бот проверяет рынки каждые 15 минут. Ответ на кнопки приходит с задержкой "
             "до 15 минут, это нормально. Если ответа нет дольше 40 минут, что-то сломалось."]
    return "\n".join(lines)


# ---------- Telegram ----------
def tg_call(token, method, **params):
    url = "https://api.telegram.org/bot%s/%s" % (token, method)
    return http_json(url, data=urllib.parse.urlencode(params).encode(), timeout=60)


def tg_send(token, chat_id, text):
    for i in range(0, len(text), 3800):
        tg_call(token, "sendMessage", chat_id=chat_id, text=text[i:i + 3800],
                reply_markup=json.dumps(KEYBOARD))


def handle_updates(token, chat_id, state, markets, now):
    res = tg_call(token, "getUpdates", offset=state.get("offset", 0), timeout=0)
    for upd in res.get("result", []):
        state["offset"] = upd["update_id"] + 1
        msg = upd.get("message")
        if not msg or str(msg["chat"]["id"]) != str(chat_id):
            continue
        text = (msg.get("text") or "").lower()
        if text.startswith("/start"):
            tg_send(token, chat_id, "Привет! Внизу две кнопки: «Отчёт» и «Будильник».")
        elif "отч" in text:
            tg_send(token, chat_id, build_stats(state, markets, now))
        elif "будильник" in text or "⏰" in text:
            tg_send(token, chat_id, build_alive(state, now, msg.get("date", now)))


def main():
    token = os.environ["TG_TOKEN"]
    chat_id = os.environ["TG_CHAT_ID"]
    force = os.environ.get("FORCE") == "1"
    now = time.time()
    state = load_state()
    state.setdefault("since", now)
    state.setdefault("runs", []).append(now)

    results = [scan_market(m) for m in MARKETS]
    update_zones(state, results, MARKETS, now)
    alerts = [] if force else pick_alerts(state, results, MARKETS, now)

    try:
        handle_updates(token, chat_id, state, MARKETS, now)
    except Exception as e:
        print("кнопки: ошибка", e)

    if force:
        text = build_report(results)
        if ERRORS:
            text += "\n\n⚠️ Ошибок запросов: %d. Первая: %s" % (len(ERRORS), ERRORS[0])
        tg_send(token, chat_id, text)
    elif alerts:
        tg_send(token, chat_id, build_alert(alerts))
    elif ERRORS and all(r["price"] is None and not r["closed"] for r in results):
        if now - state.get("err_t", 0) > 6 * 3600:
            state["err_t"] = now
            tg_send(token, chat_id, "⚠️ Не удалось получить данные ни по одному рынку. Первая ошибка: %s" % ERRORS[0])

    prune_state(state, now)
    save_state(state)
    print("запусков в журнале:", len(state["runs"]), "ошибок запросов:", len(ERRORS))


if __name__ == "__main__":
    main()
