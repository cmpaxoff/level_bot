import json
import math
import os
import time
import urllib.parse
import urllib.request

import liquidity

# ---------- ВАШИ РЫНКИ (можно менять) ----------
# src: binance или yahoo; tickers: пробуются по очереди; scale: размер зон
# относительно крипты (у форекса движения меньше, поэтому зоны уже)
MARKETS = [
    {"label": "₿ BTC/USDT",      "name": "BTC/USDT",     "src": "binance", "tickers": ["BTCUSDT"],            "scale": 1.0},
    {"label": "🥇 Золото XAU/USD", "name": "Gold XAU/USD", "src": "yahoo",   "tickers": ["XAUUSD=X", "GC=F"],   "scale": 0.5},
    {"label": "💶 EUR/USD",      "name": "EUR/USD",      "src": "yahoo",   "tickers": ["EURUSD=X"],           "scale": 0.2},
    {"label": "💷 GBP/USD",      "name": "GBP/USD",      "src": "yahoo",   "tickers": ["GBPUSD=X"],           "scale": 0.2},
    {"label": "💴 USD/JPY",      "name": "USD/JPY",      "src": "yahoo",   "tickers": ["USDJPY=X"],           "scale": 0.2},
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
KEYBOARD = {"keyboard": [[{"text": "📊 Отчёт"}, {"text": "⏰ Будильник"}],
                         [{"text": "🧮 Риск"}, {"text": "📈 График"}]],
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
    o = [float(r[1]) for r in rows]
    v = [float(r[5]) for r in rows]
    return h, l, c, [r[0] / 1000.0 for r in rows], o, v


def fetch_yahoo(ticker, tf):
    url = "https://query1.finance.yahoo.com/v8/finance/chart/%s?interval=%s&range=%s" % (
        urllib.parse.quote(ticker, safe=""), tf, YRANGE[tf])
    data = http_json(url, headers={"User-Agent": "Mozilla/5.0"})
    res = data["chart"]["result"][0]
    ts = res["timestamp"]
    q = res["indicators"]["quote"][0]
    h, l, c, t, o, v = [], [], [], [], [], []
    vols = q.get("volume") or []
    for i in range(len(ts)):
        if (q["high"][i] is None or q["low"][i] is None or q["close"][i] is None
                or q["open"][i] is None):
            continue
        o.append(q["open"][i])
        v.append((vols[i] or 0) if i < len(vols) else 0)
        h.append(q["high"][i])
        l.append(q["low"][i])
        c.append(q["close"][i])
        t.append(ts[i])
    return h[-CANDLES:], l[-CANDLES:], c[-CANDLES:], t[-CANDLES:], o[-CANDLES:], v[-CANDLES:]


def get_candles(m, tf):
    last_err = None
    for ticker in m["tickers"]:
        try:
            fn = fetch_binance if m["src"] == "binance" else fetch_yahoo
            h, l, c, tl, o, v = fn(ticker, tf)
            if len(c) >= 200:
                return ticker, h, l, c, tl, o, v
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
            ticker, h, l, c, tl, o, v = get_candles(m, tf)
        except Exception as e:
            ERRORS.append(str(e))
            continue
        if time.time() - tl[-1] > STALE_SEC:
            out["closed"] = True
            return out
        out["ticker"], out["price"] = ticker, c[-1]
        if tf == "5m":
            out["path"] = (tl, h, l, c)
        if tf in ("5m", "15m"):
            out.setdefault("ohlc", {})[tf] = (tl, o, h, l, c, v)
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
            state.setdefault("pending", []).append({
                "t": now, "m": lab, "s": 1 if z["support"] else 0, "lo": z["lo"], "hi": z["hi"],
                "tf": z["tf"], "sc": scale[lab], "rel": round(z["reliability"])})
            chosen.append(z)
        if chosen:
            out.append((r, chosen))
    return out


TFSEC = {"1m": 60, "5m": 300, "15m": 900}


def evaluate_pending(state, results, now):
    """Проверяет, чем закончились прошлые оповещения: отскок (b), пробой (x) или без движения (e)."""
    paths = {r["label"]: r.get("path") for r in results}
    score = state.setdefault("score", {})
    keep = []
    for p in state.get("pending", []):
        par = PARAMS[p["tf"]]
        bounce, brk = par["bounce"] * p["sc"], par["brk"] * p["sc"]
        window = LOOKAHEAD * TFSEC[p["tf"]]
        outcome = None
        path = paths.get(p["m"])
        if path:
            tl, h, l, c = path
            for i in range(len(tl)):
                if tl[i] < p["t"]:
                    continue
                if tl[i] > p["t"] + window:
                    break
                if p["s"] == 1:
                    if c[i] < p["lo"] * (1 - brk):
                        outcome = "x"
                        break
                    if h[i] >= p["hi"] * (1 + bounce):
                        outcome = "b"
                        break
                else:
                    if c[i] > p["hi"] * (1 + brk):
                        outcome = "x"
                        break
                    if l[i] <= p["lo"] * (1 - bounce):
                        outcome = "b"
                        break
        if outcome is None and now - p["t"] > window + 600:
            outcome = "e"
        if outcome is None:
            keep.append(p)
            continue
        bucket = state.setdefault("pscore", {}) if p.get("pat") else score
        sc = bucket.setdefault(p.get("pat") or p["m"], {"b": 0, "x": 0, "e": 0, "rs": 0})
        sc[outcome] += 1
        if outcome in ("b", "x"):
            sc["rs"] += p["rel"]
    state["pending"] = keep


def detect_patterns(tl, o, h, l, c, tf, now):
    """Ищет свечные паттерны на последних закрытых свечах. Возвращает (имя, бычий, индекс)."""
    out = []
    n = len(c)
    sec = TFSEC[tf]
    look = 6 if tf == "5m" else 3
    for i in range(max(2, n - look - 1), n):
        if tl[i] + sec > now:
            continue
        rng = h[i] - l[i]
        if rng <= 0:
            continue
        body = abs(c[i] - o[i])
        upper = h[i] - max(o[i], c[i])
        lower = min(o[i], c[i]) - l[i]
        if lower >= 0.6 * rng and body <= 0.3 * rng and upper <= 0.2 * rng:
            out.append(("pin", True, i))
        elif upper >= 0.6 * rng and body <= 0.3 * rng and lower <= 0.2 * rng:
            out.append(("pin", False, i))
        pb = abs(c[i - 1] - o[i - 1])
        if c[i - 1] < o[i - 1] and c[i] > o[i] and o[i] <= c[i - 1] and c[i] >= o[i - 1] and body > pb:
            out.append(("eng", True, i))
        elif c[i - 1] > o[i - 1] and c[i] < o[i] and o[i] >= c[i - 1] and c[i] <= o[i - 1] and body > pb:
            out.append(("eng", False, i))
        r2 = h[i - 2] - l[i - 2]
        b2 = abs(c[i - 2] - o[i - 2])
        if r2 > 0 and b2 >= 0.5 * r2 and pb <= 0.3 * b2:
            mid = (o[i - 2] + c[i - 2]) / 2
            if c[i - 2] < o[i - 2] and c[i] > o[i] and c[i] > mid:
                out.append(("star", True, i))
            elif c[i - 2] > o[i - 2] and c[i] < o[i] and c[i] < mid:
                out.append(("star", False, i))
    return out


def find_candle_signals(state, results, markets, now):
    """Свечной паттерн + сильная зона рядом = сигнал."""
    seen = state.setdefault("cs_seen", {})
    scale = {m["label"]: m["scale"] for m in markets}
    out = []
    for r in results:
        if r["closed"] or r["price"] is None or not r.get("ohlc"):
            continue
        lab = r["label"]
        sigs = []
        for tf, (tl, o, h, l, c, v) in r["ohlc"].items():
            for name, bull, i in detect_patterns(tl, o, h, l, c, tf, now):
                if now - (tl[i] + TFSEC[tf]) > 2700:
                    continue
                key = "%s|%s|%s|%d|%d" % (lab, tf, name, int(bull), int(tl[i]))
                if key in seen:
                    continue
                cands = [z for z in r["zones"]
                         if z["reliability"] >= ALERT_REL and l[i] <= z["hi"] and h[i] >= z["lo"]
                         and ((bull and c[i] >= z["lo"]) or ((not bull) and c[i] <= z["hi"]))]
                if not cands:
                    continue
                z = max(cands, key=lambda zz: (zz["reliability"], zz["events"]))
                zk = "z|%s|%s" % (zone_key(lab, z, scale[lab]), name)
                if now - seen.get(zk, 0) < 2 * 3600:
                    continue
                seen[key] = now
                seen[zk] = now
                state.setdefault("pending", []).append({
                    "t": now, "m": lab, "s": 1 if bull else 0, "lo": z["lo"], "hi": z["hi"],
                    "tf": z["tf"], "sc": scale[lab], "rel": round(z["reliability"]), "pat": name})
                sigs.append({"name": name, "bull": bull, "tf": tf, "ct": tl[i] + TFSEC[tf], "zone": z})
        if sigs:
            out.append((r, sigs))
    return out


PAT_TITLE = {
    ("pin", True): "🔨 Бычий пин-бар", ("pin", False): "🔨 Медвежий пин-бар",
    ("eng", True): "🟢 Бычье поглощение", ("eng", False): "🔴 Медвежье поглощение",
    ("star", True): "⭐ Утренняя звезда", ("star", False): "⭐ Вечерняя звезда",
}
PAT_SHORT = {"pin": "Пин-бар", "eng": "Поглощение", "star": "Звезда"}


def signal_text(r, sig):
    from datetime import datetime, timezone
    z = sig["zone"]
    where = "поддержки" if sig["bull"] else "сопротивления"
    hint = "⬆️ возможен отскок вверх" if sig["bull"] else "⬇️ возможен отскок вниз"
    t = datetime.fromtimestamp(sig["ct"], timezone.utc).strftime("%H:%M")
    return ("🕯 Свечной сигнал · %s · цена %s\n%s у %s %s\n"
            "   зона: надёжность %d%% · подходов %d · %s\n"
            "   свеча %s закрылась в %s UTC\n   %s\n"
            "ℹ️ Это не прогноз, результат бот проверит и покажет в отчёте.") % (
        r["label"], fmt(r["price"]), PAT_TITLE[(sig["name"], sig["bull"])], where, fmt(z["center"]),
        round(z["reliability"]), z["events"], z["tf"], sig["tf"], t, hint)


def prune_state(state, now):
    state["runs"] = [t for t in state.get("runs", []) if now - t < 26 * 3600]
    state["events"] = [e for e in state.get("events", []) if now - e["t"] < 86400]
    state["zones"] = {k: v for k, v in state.get("zones", {}).items() if now - v["t"] < 86400}
    state["sent"] = {k: t for k, t in state.get("sent", {}).items() if now - t < 2 * COOLDOWN}
    state["pending"] = [p for p in state.get("pending", []) if now - p["t"] < 2 * 86400]
    state["cs_seen"] = {k: t for k, t in state.get("cs_seen", {}).items() if now - t < 6 * 3600}


# ---------- тексты ----------
def build_alert(pairs):
    parts = ["🔔 Цена рядом с сильной зоной"]
    for r, zones in pairs:
        parts.append(market_block(r, zones))
    parts.append("ℹ️ Процент по истории, это не прогноз.")
    return "\n\n".join(parts)


# ---------- графики ----------
def make_chart(r, m, path, mark=None):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from datetime import datetime, timezone
    tl, h, l, c = r["path"]
    n = min(150, len(c))
    tl, h, l, c = tl[-n:], h[-n:], l[-n:], c[-n:]
    o = [c[0]] + c[:-1]
    bg, fg = "#0d1117", "#c9d1d9"
    up, dn = "#2ea043", "#f85149"
    fig, ax = plt.subplots(figsize=(7, 5), dpi=110)
    fig.patch.set_facecolor(bg)
    ax.set_facecolor(bg)
    span = max(h) - min(l)
    for i in range(n):
        col = up if c[i] >= o[i] else dn
        ax.vlines(i, l[i], h[i], color=col, linewidth=0.8)
        top, bot = max(o[i], c[i]), min(o[i], c[i])
        if top - bot < span * 0.0008:
            top = bot + span * 0.0008
        ax.vlines(i, bot, top, color=col, linewidth=2.2)
    pad = span * 0.08
    ymin, ymax = min(l) - pad, max(h) + pad
    ax.set_ylim(ymin, ymax)
    ax.set_xlim(-1, n + n * 0.02)
    zs = [z for z in r["zones"] if ymin <= z["center"] <= ymax]
    zs.sort(key=lambda z: -z["reliability"])
    for z in zs[:6]:
        col = up if z["support"] else dn
        ax.axhspan(z["lo"], z["hi"], color=col, alpha=0.22, linewidth=0)
        ax.axhline(z["center"], color=col, linewidth=0.8, linestyle="--")
        word = "Поддержка" if z["support"] else "Сопротивление"
        ax.text(0, z["center"], " %s %s · %d%% · %s" % (word, fmt(z["center"]), round(z["reliability"]), z["tf"]),
                color=col, fontsize=8, va="bottom", ha="left")
    ax.axhline(c[-1], color="#8b949e", linewidth=0.8)
    ax.text(n - 1, c[-1], fmt(c[-1]) + " ", color=fg, fontsize=8, ha="right", va="bottom")
    blue = "#58a6ff"
    for lv in r.get("liq", []):
        if ymin <= lv["p"] <= ymax:
            ax.axhline(lv["p"], color=blue, linewidth=0.9, linestyle=":")
            ax.text(n - 1, lv["p"], lv["k"] + " " + fmt(lv["p"]) + " ", color=blue, fontsize=7,
                    ha="right", va="bottom" if lv["hi"] else "top")
    if mark:
        k = None
        for i in range(n):
            if tl[i] >= mark[0] - 1:
                k = i
                break
        if k is not None:
            gold = "#d29922"
            ax.axvspan(k - 0.7, k + 0.7, color=gold, alpha=0.30, linewidth=0)
            ax.annotate(mark[1], xy=(k, h[k]), xytext=(k, min(h[k] + pad * 0.7, ymax)),
                        color=gold, fontsize=9, ha="center",
                        arrowprops=dict(arrowstyle="->", color=gold))
    ticks = list(range(0, n, max(1, n // 5)))
    ax.set_xticks(ticks)
    ax.set_xticklabels([datetime.fromtimestamp(tl[i], timezone.utc).strftime("%H:%M") for i in ticks],
                       color=fg, fontsize=8)
    ax.tick_params(colors=fg, labelsize=8)
    for sp in ax.spines.values():
        sp.set_color("#30363d")
    ax.yaxis.tick_right()
    ax.set_title("%s · 5m · UTC" % m["name"], color=fg, fontsize=11)
    fig.tight_layout()
    fig.savefig(path, facecolor=bg)
    plt.close(fig)


def make_charts(results, state, now):
    os.makedirs("charts", exist_ok=True)
    stamps = state.setdefault("chart_t", {})
    for i, m in enumerate(MARKETS):
        r = results[i]
        if r["closed"] or not r.get("path"):
            continue
        try:
            make_chart(r, m, "charts/chart_%d.png" % i)
            stamps[m["label"]] = now
        except Exception as e:
            print("график не построен:", m["name"], e)


# ---------- Telegram ----------
def tg_photo(token, chat_id, path, caption):
    boundary = "----lvl%d" % int(time.time() * 1000)
    body = bytearray()
    for name, value in (("chat_id", str(chat_id)), ("caption", caption)):
        body.extend(('--%s\r\nContent-Disposition: form-data; name="%s"\r\n\r\n%s\r\n' % (
            boundary, name, value)).encode("utf-8"))
    with open(path, "rb") as f:
        data = f.read()
    body.extend(('--%s\r\nContent-Disposition: form-data; name="photo"; filename="chart.png"\r\n'
                 'Content-Type: image/png\r\n\r\n' % boundary).encode())
    body.extend(data)
    body.extend(("\r\n--%s--\r\n" % boundary).encode())
    url = "https://api.telegram.org/bot%s/sendPhoto" % token
    req = urllib.request.Request(url, data=bytes(body),
                                 headers={"Content-Type": "multipart/form-data; boundary=" + boundary})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode())


def tg_call(token, method, **params):
    url = "https://api.telegram.org/bot%s/%s" % (token, method)
    return http_json(url, data=urllib.parse.urlencode(params).encode(), timeout=60)


def tg_send(token, chat_id, text):
    for i in range(0, len(text), 3800):
        tg_call(token, "sendMessage", chat_id=chat_id, text=text[i:i + 3800],
                reply_markup=json.dumps(KEYBOARD))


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
    evaluate_pending(state, results, now)
    liquidity.build(results, MARKETS, now, state)
    make_charts(results, state, now)
    alerts = [] if force else pick_alerts(state, results, MARKETS, now)
    csigs = [] if force else find_candle_signals(state, results, MARKETS, now)
    sweeps = [] if force else liquidity.find_sweeps(state, results, MARKETS, now)

    if force:
        text = build_report(results)
        if ERRORS:
            text += "\n\n⚠️ Ошибок запросов: %d. Первая: %s" % (len(ERRORS), ERRORS[0])
        tg_send(token, chat_id, text)
    elif alerts or csigs or sweeps:
        idx = {m["label"]: i for i, m in enumerate(MARKETS)}
        for r, zones in alerts:
            path = "charts/chart_%d.png" % idx[r["label"]]
            try:
                if os.path.exists(path):
                    tg_photo(token, chat_id, path, "%s · график с зонами" % r["label"])
            except Exception as e:
                print("фото не отправлено:", e)
        if alerts:
            tg_send(token, chat_id, build_alert(alerts))
        for r, sigs in csigs:
            i = idx[r["label"]]
            for sig in sigs:
                text = signal_text(r, sig)
                try:
                    os.makedirs("sigcharts", exist_ok=True)
                    p = "sigcharts/sig_%d.png" % i
                    make_chart(r, MARKETS[i], p, mark=(sig["ct"] - TFSEC[sig["tf"]], PAT_SHORT[sig["name"]]))
                    tg_photo(token, chat_id, p, text)
                except Exception as e:
                    print("фото сигнала не отправлено:", e)
                    tg_send(token, chat_id, text)
        for r, sigs in sweeps:
            i = idx[r["label"]]
            for sig in sigs:
                text = liquidity.sweep_text(r, sig)
                try:
                    os.makedirs("sigcharts", exist_ok=True)
                    p = "sigcharts/sweep_%d.png" % i
                    make_chart(r, MARKETS[i], p, mark=(sig["ct"] - 300, "Снятие ликвидности"))
                    tg_photo(token, chat_id, p, text)
                except Exception as e:
                    print("фото сигнала не отправлено:", e)
                    tg_send(token, chat_id, text)
    elif ERRORS and all(r["price"] is None and not r["closed"] for r in results):
        if now - state.get("err_t", 0) > 6 * 3600:
            state["err_t"] = now
            tg_send(token, chat_id, "⚠️ Не удалось получить данные ни по одному рынку. Первая ошибка: %s" % ERRORS[0])

    prune_state(state, now)
    save_state(state)
    print("запусков в журнале:", len(state["runs"]), "ошибок запросов:", len(ERRORS))


if __name__ == "__main__":
    main()
