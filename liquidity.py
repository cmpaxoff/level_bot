"""Ликвидность: уровни скопления стопов, снятие ликвидности и активность рынка по часам."""
from datetime import datetime, timezone

TFSEC = {"5m": 300, "15m": 900}
NAMES = {
    "PDH": "максимум вчерашнего дня", "PDL": "минимум вчерашнего дня",
    "ASH": "максимум азиатской сессии", "ASL": "минимум азиатской сессии",
    "EQH": "равные максимумы", "EQL": "равные минимумы",
}
EQ_TOL = 0.0008      # допуск «равных» уровней (умножается на scale)
MAX_DIST = 0.03      # уровни дальше 3% от цены не показываем (умножается на scale)
SWEEP_EPS = 0.0003   # насколько глубоко надо вылететь за уровень (умножается на scale)


def fmt(p):
    if p < 10:
        return "%.5f" % p
    if p < 200:
        return "%.3f" % p
    return "%.2f" % p


def _levels(r, scale, now):
    tl, o, h, l, c, v = r["ohlc"]["15m"]
    price = r["price"]
    n = len(c)
    out = []
    today = int(now // 86400)
    days = {}
    for i in range(n):
        days.setdefault(int(tl[i] // 86400), []).append(i)
    prev = [d for d in days if d < today and len(days[d]) >= 40]
    if prev:
        idx = days[max(prev)]
        out.append({"k": "PDH", "p": max(h[i] for i in idx), "hi": True})
        out.append({"k": "PDL", "p": min(l[i] for i in idx), "hi": False})
    hour_now = int(now % 86400 // 3600)
    ad = today if hour_now >= 7 else today - 1
    if ad in days:
        idx = [i for i in days[ad] if int(tl[i] % 86400 // 3600) < 7]
        if len(idx) >= 12:
            out.append({"k": "ASH", "p": max(h[i] for i in idx), "hi": True})
            out.append({"k": "ASL", "p": min(l[i] for i in idx), "hi": False})
    tol = EQ_TOL * scale
    start = max(3, n - 500)
    ph, pl = [], []
    for i in range(start, n - 3):
        if h[i] == max(h[i - 3:i + 4]):
            ph.append((h[i], i))
        if l[i] == min(l[i - 3:i + 4]):
            pl.append((l[i], i))
    for pts, is_high in ((sorted(ph), True), (sorted(pl), False)):
        group = []
        for p, i in pts + [(None, None)]:
            if group and (p is None or p > group[0][0] * (1 + tol)):
                idxs = sorted(g[1] for g in group)
                if len(group) >= 2 and idxs[-1] - idxs[0] >= 4:
                    last = idxs[-1]
                    if is_high:
                        level = max(g[0] for g in group)
                        swept = max(h[last + 1:], default=0) > level * (1 + tol / 2)
                    else:
                        level = min(g[0] for g in group)
                        swept = min(l[last + 1:], default=1e18) < level * (1 - tol / 2)
                    if not swept:
                        out.append({"k": "EQH" if is_high else "EQL", "p": level, "hi": is_high})
                group = []
            if p is not None:
                group.append((p, i))
    res = []
    for lv in out:
        if lv["hi"] and lv["p"] < price:
            continue
        if (not lv["hi"]) and lv["p"] > price:
            continue
        if abs(lv["p"] - price) / price > MAX_DIST * scale:
            continue
        res.append(lv)
    res.sort(key=lambda lv: abs(lv["p"] - price))
    return res[:8]


def _activity(r):
    tl, o, h, l, c, v = r["ohlc"]["15m"]
    n = len(c)
    rng = [(h[i] - l[i]) / c[i] for i in range(n)]
    by = {}
    for i in range(n):
        by.setdefault(int(tl[i] % 86400 // 3600), []).append(rng[i])
    avg = {hr: sum(x) / len(x) for hr, x in by.items() if len(x) >= 8}
    top = sorted(avg, key=lambda k: -avg[k])[:3]
    base = sum(rng) / n
    k = min(4, n)
    now_r = (sum(rng[-k:]) / k) / base if base > 0 else None
    vol = None
    if sum(v) > 0:
        vbase = sum(v) / n
        vol = (sum(v[-k:]) / k) / vbase if vbase > 0 else None
    return {"top": top, "now": round(now_r, 2) if now_r else None, "vol": round(vol, 2) if vol else None}


def build(results, markets, now, state):
    """Считает уровни ликвидности и активность, кладёт их в результаты и в состояние."""
    scale = {m["label"]: m["scale"] for m in markets}
    liq = state.setdefault("liq", {})
    act = state.setdefault("act", {})
    for r in results:
        lab = r["label"]
        r["liq"] = []
        if r["closed"] or r["price"] is None or "15m" not in r.get("ohlc", {}):
            liq.pop(lab, None)
            act.pop(lab, None)
            continue
        try:
            r["liq"] = _levels(r, scale[lab], now)
            liq[lab] = [[lv["k"], lv["p"]] for lv in r["liq"][:6]]
            r["act"] = _activity(r)
            act[lab] = r["act"]
        except Exception as e:
            print("ликвидность: ошибка", lab, e)


def find_sweeps(state, results, markets, now):
    """Снятие ликвидности: цена вылетела за уровень и закрылась обратно."""
    seen = state.setdefault("cs_seen", {})
    scale = {m["label"]: m["scale"] for m in markets}
    out = []
    for r in results:
        if r["closed"] or r["price"] is None or "5m" not in r.get("ohlc", {}):
            continue
        lab = r["label"]
        eps = SWEEP_EPS * scale[lab]
        tl, o, h, l, c, v = r["ohlc"]["5m"]
        n = len(c)
        sigs = []
        for lv in r.get("liq", []):
            L = lv["p"]
            for i in range(max(3, n - 7), n):
                if tl[i] + 300 > now or now - (tl[i] + 300) > 2700:
                    continue
                if lv["hi"]:
                    ok = h[i] > L * (1 + eps) and c[i] < L and max(h[i - 3:i]) <= L * (1 + eps)
                else:
                    ok = l[i] < L * (1 - eps) and c[i] > L and min(l[i - 3:i]) >= L * (1 - eps)
                if not ok:
                    continue
                key = "sw|%s|%s|%d|%d" % (lab, lv["k"], int(L * 100), int(tl[i]))
                zk = "sz|%s|%s|%d" % (lab, lv["k"], int(L * 100))
                if key in seen or now - seen.get(zk, 0) < 3 * 3600:
                    continue
                seen[key] = now
                seen[zk] = now
                bull = not lv["hi"]
                wick = l[i] if bull else h[i]
                state.setdefault("pending", []).append({
                    "t": now, "m": lab, "s": 1 if bull else 0,
                    "lo": wick if bull else L, "hi": L if bull else wick,
                    "tf": "5m", "sc": scale[lab], "rel": 0, "pat": "sweep"})
                sigs.append({"bull": bull, "tf": "5m", "ct": tl[i] + 300, "level": lv, "wick": wick})
        if sigs:
            out.append((r, sigs))
    return out


def sweep_text(r, sig):
    lv = sig["level"]
    t = datetime.fromtimestamp(sig["ct"], timezone.utc).strftime("%H:%M")
    if sig["bull"]:
        head = "🟢 Снят низ: цена вынесла %s %s и вернулась выше" % (NAMES[lv["k"]], fmt(lv["p"]))
        hint = "⬆️ возможен разворот вверх"
    else:
        head = "🔴 Снят верх: цена вынесла %s %s и вернулась ниже" % (NAMES[lv["k"]], fmt(lv["p"]))
        hint = "⬇️ возможен разворот вниз"
    act = (r.get("act") or {}).get("now")
    extra = " · активность сейчас ×%.1f от обычной" % act if act else ""
    return ("💧 Снятие ликвидности · %s · цена %s\n%s\n   %s\n   свеча 5m закрылась в %s UTC%s\n"
            "ℹ️ Это не прогноз, результат бот проверит и покажет в отчёте.") % (
        r["label"], fmt(r["price"]), head, hint, t, extra)
