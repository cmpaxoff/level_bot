import json
import os
import urllib.parse
import urllib.request

BASE = "https://data-api.binance.vision"
TOP_N = 25
TIMEFRAMES = ["1m", "5m", "15m"]
CANDLES = 1000
PIVOT_K = 5
MIN_TOUCHES = 3
LOOKAHEAD = 20
MIN_EVENTS = 10
MAX_DIST = 0.03
SHOW_TOP = 12
STABLES = {"USDC", "FDUSD", "TUSD", "USDP", "DAI", "EUR", "USDE", "BUSD"}

PARAMS = {
    "1m":  {"tol": 0.0015, "bounce": 0.0030, "brk": 0.0010},
    "5m":  {"tol": 0.0020, "bounce": 0.0040, "brk": 0.0015},
    "15m": {"tol": 0.0030, "bounce": 0.0060, "brk": 0.0020},
}

ALERT_DIST = 0.4
ALERT_REL = 60
ERRORS = []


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


def scan_series(h, l, c, tf):
    p = PARAMS[tf]
    zones = cluster_zones(find_pivots(h, l, PIVOT_K), p["tol"], MIN_TOUCHES)
    price = c[-1]
    result = []
    for z in zones:
        if abs(z["center"] - price) / price > MAX_DIST:
            continue
        evaluate_zone(z, h, l, c, p["bounce"], p["brk"], LOOKAHEAD)
        z["type"] = "поддержка" if z["center"] < price else "сопротивление"
        z["dist_pct"] = (z["center"] - price) / price * 100
        result.append(z)
    return result


def http_json(url, data=None, timeout=40):
    req = urllib.request.Request(url, data=data)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def get_symbols(n):
    rows = http_json(BASE + "/api/v3/ticker/24hr")
    items = []
    for t in rows:
        s = t["symbol"]
        if not s.endswith("USDT"):
            continue
        if s[:-4] in STABLES:
            continue
        items.append((float(t["quoteVolume"]), s))
    items.sort(reverse=True)
    return [s for _, s in items[:n]]


def get_candles(symbol, tf):
    url = f"{BASE}/api/v3/klines?symbol={symbol}&interval={tf}&limit={CANDLES}"
    rows = http_json(url)
    h = [float(r[2]) for r in rows]
    l = [float(r[3]) for r in rows]
    c = [float(r[4]) for r in rows]
    return h, l, c


def run_scan(tfs):
    found = []
    for sym in get_symbols(TOP_N):
        for tf in tfs:
            try:
                h, l, c = get_candles(sym, tf)
            except Exception as e:
                ERRORS.append(str(e))
                continue
            if len(c) < 200:
                continue
            for z in scan_series(h, l, c, tf):
                if z["events"] >= MIN_EVENTS:
                    z["symbol"], z["tf"] = sym, tf
                    found.append(z)
    found.sort(key=lambda z: (z["reliability"], z["events"]), reverse=True)
    return found


def line(z):
    return "%s %s %s\nзона %.4f (%+.2f%%), подходов %d, отскок %d%%\n" % (
        z["symbol"], z["tf"], z["type"], z["center"],
        z["dist_pct"], z["events"], round(z["reliability"]))


def format_report(found, tfs):
    if not found:
        return "Подходящих зон не найдено (подходов меньше %d)." % MIN_EVENTS
    lines = ["Топ зон (%s), надёжность по истории:" % ", ".join(tfs), ""]
    for z in found[:SHOW_TOP]:
        lines.append(line(z))
    lines.append("Процент посчитан по истории, это не прогноз и не совет по сделкам.")
    return "\n".join(lines)


def tg_send(token, chat_id, text):
    url = "https://api.telegram.org/bot%s/sendMessage" % token
    for i in range(0, len(text), 3800):
        data = urllib.parse.urlencode({"chat_id": chat_id, "text": text[i:i + 3800]}).encode()
        http_json(url, data=data, timeout=60)


def main():
    token = os.environ["TG_TOKEN"]
    chat_id = os.environ["TG_CHAT_ID"]
    force = os.environ.get("FORCE") == "1"
    try:
        found = run_scan(TIMEFRAMES)
    except Exception as e:
        if force:
            tg_send(token, chat_id, "Ошибка сканирования: %s" % e)
        raise
    print("зон найдено:", len(found), "ошибок запросов:", len(ERRORS))
    if force:
        text = format_report(found, TIMEFRAMES)
        if ERRORS:
            text += "\n\nОшибок запросов к бирже: %d. Первая: %s" % (len(ERRORS), ERRORS[0])
        tg_send(token, chat_id, text)
        return
    near = [z for z in found
            if abs(z["dist_pct"]) <= ALERT_DIST and z["reliability"] >= ALERT_REL]
    if near:
        lines = ["Цена рядом с сильной зоной:", ""]
        for z in near[:8]:
            lines.append(line(z))
        lines.append("Процент посчитан по истории, это не прогноз.")
        tg_send(token, chat_id, "\n".join(lines))


if __name__ == "__main__":
    main()
  
