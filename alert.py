#!/usr/bin/env python3
"""Alerta diaria de zonas de compra de BTC.

Corre con launchd una vez al día (instalar con install.sh). Solo librería estándar (Python 3.9+).
Calcula el nivel con signals.py, lo compara con el último aviso y notifica solo si cambia.

Uso:
  alert.py              corrida normal (notifica si hay evento; lunes manda resumen semanal)
  alert.py --dry-run    calcula e imprime, no notifica ni guarda estado
  alert.py --status     manda ahora el estado actual a todos los canales
  alert.py --test       manda una notificación de prueba (no toca el canal de Telegram)
  alert.py --telegram-preview   publica en el canal de Telegram el mensaje del nivel actual

Config: <APP_DIR>/config.json  {"ntfy_topic": "...", "webhook_url": "...", "macos": true,
        "telegram_token": "...", "telegram_chat": "@canal", "telegram_thread": 0, "page_url": "...", "telegram_weekly": false}
Telegram es el canal público: solo recibe cambios de nivel y Hash Ribbons, nunca fallas técnicas.
APP_DIR = ~/Library/Application Support/btc-buy-alerts (o la variable BTC_ALERTS_DIR)
"""
import datetime as dt
import json
import os
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import signals as S  # noqa: E402

APP_DIR = os.environ.get("BTC_ALERTS_DIR", os.path.expanduser("~/Library/Application Support/btc-buy-alerts"))
CONFIG = os.path.join(APP_DIR, "config.json")
STATE = os.path.join(APP_DIR, "state.json")
UA = {"User-Agent": "btc-buy-alerts/1.0"}
STALE_DAYS = 12          # BGeometrics gratis viene con ~7 días de retraso; más de 12 = algo anda mal
FAIL_ALERT_AFTER = 2     # corridas fallidas seguidas antes de avisar

GUIDE = {
    1: "Zona de acumulación temprana. En este nivel exacto, 69% de días positivos a 1 año desde 2014; "
       "peor caso −45% (2014). Entradas pequeñas y escalonadas.",
    2: "Precio bajo el costo promedio de toda la red. Históricamente cerca del piso, pero en 2014 y 2022 "
       "cayó otro 30–45%. Aumentar ritmo de compra, sin ir con todo.",
    3: "Máxima convicción: 100% de días positivos a 1 año desde 2014 (peor +12%). Zona para completar la posición.",
}
HR_GUIDE = ("Hash Ribbons: los mineros terminaron de capitular. Dentro de la zona, los 7 episodios desde 2014 "
            "fueron positivos a 1 año (peor día +21%). Es la señal de mejor calidad del sistema.")


def log(msg):
    print(f"[{dt.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def get_json(url, tries=3):
    last = None
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30) as r:
                return json.loads(r.read().decode())
        except Exception as e:  # noqa: BLE001
            last = e
            if getattr(e, "code", None) == 429:   # límite de consultas: reintentar solo gasta más cupo
                break
            time.sleep(3 * (i + 1))
    raise RuntimeError(f"{url.split('?')[0]}: {last}")


def load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return default


def save(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def utc_date(ts):
    return dt.datetime.fromtimestamp(int(float(ts)), dt.timezone.utc).date()


# ---------------------------------------------------------------- datos
def fetch_bg(state):
    """Realized price, LTH/STH realized price y SOPR de BGeometrics (plan gratis, 4 de 15 consultas/día).
    Si falla, usa el último valor guardado en el estado y lo marca."""
    cache = state.setdefault("bg_cache", {})
    out, errors = {}, []
    for ep, field in [("realized-price", "realizedPrice"), ("lth-realized-price", "lthRealizedPrice"),
                      ("sth-realized-price", "sthRealizedPrice"), ("sopr", "sopr")]:
        try:
            j = get_json(f"https://bitcoin-data.com/v1/{ep}/last", tries=2)
            out[ep] = {"d": j["d"], "v": float(j[field])}
            cache[ep] = out[ep]
        except Exception as e:  # noqa: BLE001
            errors.append(str(e))
            if ep in cache:
                out[ep] = dict(cache[ep], cached=True)
            if getattr(getattr(e, "__cause__", None), "code", None) == 429 or "429" in str(e):
                for rest in ("realized-price", "lth-realized-price", "sth-realized-price", "sopr"):
                    if rest not in out and rest in cache:
                        out[rest] = dict(cache[rest], cached=True)
                break
    return out, errors


def fetch_series():
    """Precio diario desde 2010 (blockchain.info) + cierres de Kraken + precio en vivo; hashrate 1 año."""
    px = {}
    for v in get_json("https://api.blockchain.info/charts/market-price?timespan=all&format=json&sampled=false")["values"]:
        if v["y"] > 0:
            px[utc_date(v["x"])] = float(v["y"])
    k = get_json("https://api.kraken.com/0/public/OHLC?pair=XBTUSD&interval=1440")["result"]
    for row in next(v for kk, v in k.items() if kk != "last"):
        px[utc_date(row[0])] = float(row[4])
    t = get_json("https://api.kraken.com/0/public/Ticker?pair=XBTUSD")["result"]
    live = float(next(iter(t.values()))["c"][0])
    today = dt.datetime.now(dt.timezone.utc).date()
    px[today] = live
    hr = {}
    for v in get_json("https://api.blockchain.info/charts/hash-rate?timespan=1year&format=json&sampled=false")["values"]:
        hr[utc_date(v["x"])] = float(v["y"])
    return px, hr, live, today


def daily(d, start, end, interp=5):
    """Dict fecha→valor a lista diaria; rellena huecos cortos (<= interp días) linealmente."""
    days = (end - start).days + 1
    xs = [d.get(start + dt.timedelta(i)) for i in range(days)]
    i = 0
    while i < days:
        if xs[i] is None:
            j = i
            while j < days and xs[j] is None:
                j += 1
            if 0 < i and j < days and j - i <= interp:
                a, b = xs[i - 1], xs[j]
                for kk in range(i, j):
                    xs[kk] = a + (b - a) * (kk - i + 1) / (j - i + 1)
            i = j
        else:
            i += 1
    return xs


def fng():
    try:
        return int(get_json("https://api.alternative.me/fng/?limit=1")["data"][0]["value"])
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------- mensaje
def money(v):
    return "—" if v is None else f"${v:,.0f}"


def build_snapshot(state):
    px, hr, live, today = fetch_series()
    bg, bg_err = fetch_bg(state)
    if "realized-price" not in bg or "lth-realized-price" not in bg:
        raise RuntimeError("Sin precio realizado de BGeometrics (ni en caché): " + "; ".join(bg_err))
    start = min(px)
    price = daily(px, start, today)
    hashrate = daily(hr, start, today)
    n = len(price)
    rp = [None] * n
    lth = [None] * n
    rp[-1] = bg["realized-price"]["v"]
    lth[-1] = bg["lth-realized-price"]["v"]
    rows = S.compute(price, rp, lth, hashrate)
    r = rows[-1]
    bg_date = dt.date.fromisoformat(bg["realized-price"]["d"])
    return {
        "date": today.isoformat(), "price": live, "level": r["level"], "level_name": S.LEVEL_NAMES[r["level"]],
        "mvrv": r["mvrv"], "rp": r["rp"], "lth": r["lth"], "sma200w": r["sma200w"],
        "pi_ratio": r["pi_ratio"], "pi_line": r["pi_line"], "pi_ema": r["pi_ema"],
        "hash_ribbons": r["hash_ribbons"], "miner_capitulation": r["miner_capitulation"],
        "cond": r["cond"],
        "sth": bg.get("sth-realized-price", {}).get("v"), "sopr": bg.get("sopr", {}).get("v"),
        "fng": fng(), "onchain_date": bg_date.isoformat(), "onchain_age": (today - bg_date).days,
        "bg_cached": any(v.get("cached") for v in bg.values()), "bg_errors": bg_err,
        "ath": max(p for p in price if p is not None),
    }


def body(s, headline=None):
    c = s["cond"]
    tick = lambda b: "✅" if b else "·"
    lines = []
    if headline:
        lines += [headline, ""]
    lines += [
        f"BTC {money(s['price'])} · Nivel {s['level']} ({s['level_name']})"
        + (" · Hash Ribbons ✅" if s["hash_ribbons"] else ""),
        "",
        "Condiciones:",
        f"{tick(c['mvrv_l1'])} MVRV < 1.2 → {money(s['rp'] * 1.2)}  (MVRV {s['mvrv']:.2f})",
        f"{tick(c['below_200w'])} Bajo media 200 semanas → {money(s['sma200w'])}",
        f"{tick(c['mvrv_l2'])} MVRV < 1.0 (precio realizado) → {money(s['rp'])}",
        f"{tick(c['below_lth'])} Bajo LTH realized price → {money(s['lth'])}",
        f"{tick(c['mvrv_l3'])} MVRV < 0.9 → {money(s['rp'] * 0.9)}",
        f"{tick(c['pi_bottom'])} Pi Cycle Bottom (EMA150 {money(s['pi_ema'])} vs {money(s['pi_line'])})",
        f"{tick(s['hash_ribbons'])} Hash Ribbons compra"
        + (" (mineros capitulando ahora)" if s["miner_capitulation"] else ""),
        "",
        f"Contexto: F&G {s['fng'] if s['fng'] is not None else '—'} · SOPR {s['sopr'] or 0:.3f} · "
        f"STH RP {money(s['sth'])} · {s['price'] / s['ath'] - 1:+.0%} desde ATH",
        f"Onchain al {s['onchain_date']} ({s['onchain_age']}d de retraso"
        + (", desde caché" if s["bg_cached"] else "") + ")",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------- envío
def notify(cfg, title, text, priority="default", tags="", payload=None):
    sent = []
    if cfg.get("macos", True):
        try:
            esc = lambda x: x.replace("\\", "\\\\").replace('"', '\\"')
            first = text.split("\n")[0]
            subprocess.run(["osascript", "-e", f'display notification "{esc(first)}" with title "{esc(title)}" sound name "Glass"'],
                           check=True, timeout=15, capture_output=True)
            sent.append("macos")
        except Exception as e:  # noqa: BLE001
            log(f"macOS falló: {e}")
    if cfg.get("ntfy_topic"):
        try:
            server = cfg.get("ntfy_server", "https://ntfy.sh").rstrip("/")
            req = urllib.request.Request(f"{server}/{cfg['ntfy_topic']}", data=text.encode(), method="POST",
                                         headers={**UA, "Title": title.encode("utf-8").decode("latin-1"),
                                                  "Priority": priority, "Tags": tags})
            urllib.request.urlopen(req, timeout=20).read()
            sent.append("ntfy")
        except Exception as e:  # noqa: BLE001
            log(f"ntfy falló: {e}")
    if cfg.get("webhook_url"):
        try:
            data = json.dumps({"title": title, "text": text, "priority": priority, **(payload or {})},
                              ensure_ascii=False).encode()
            req = urllib.request.Request(cfg["webhook_url"], data=data, method="POST",
                                         headers={**UA, "Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=20).read()
            sent.append("webhook")
        except Exception as e:  # noqa: BLE001
            log(f"webhook falló: {e}")
    log(f"Notificado [{', '.join(sent) or 'ningún canal'}]: {title}")
    return sent


# ---------------------------------------------------------------- canal público (Telegram)
# Solo recibe eventos de señal (subida/bajada de nivel, Hash Ribbons). Nunca fallas técnicas,
# datos desactualizados, pruebas internas ni el resumen semanal, salvo "telegram_weekly": true.
LEVEL_EMOJI = {0: "⚪", 1: "🟡", 2: "🟠", 3: "🟢"}
DISCLAIMER = "Material educativo. No es asesoría financiera ni recomendación de compra."


def public_text(cfg, kind, a, b, s):
    h = lambda x: x.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    lvl = s["level"]
    if kind == "up":
        head = f"{LEVEL_EMOJI[b]} <b>BTC entró al Nivel {b} · {S.LEVEL_NAMES[b]}</b>"
        why = GUIDE[b]
    elif kind == "hr":
        head = "⛏️ <b>BTC · Señal de calidad: Hash Ribbons</b>"
        why = HR_GUIDE
    elif kind == "down":
        head = f"{LEVEL_EMOJI[b]} <b>BTC baja al Nivel {b} · {S.LEVEL_NAMES[b]}</b>"
        why = (f"Lleva {S.DOWN_DAYS} días fuera del nivel {a}. "
               + ("Ya no está en zona de compra según el indicador." if b == 0 else ""))
    else:  # weekly
        head = f"{LEVEL_EMOJI[lvl]} <b>BTC · Resumen semanal: Nivel {lvl} · {S.LEVEL_NAMES[lvl]}</b>"
        why = ""
    nxt = [("Nivel 1", max(s["rp"] * 1.2, s["sma200w"] or 0)),   # basta una condición: manda la más alta
           ("Nivel 2", s["rp"]), ("Nivel 3", max(s["lth"] or 0, s["rp"] * 0.9))]
    zones = " · ".join(f"{n} {money(px)} ({px / s['price'] - 1:+.0%})" for n, px in nxt
                       if px and px < s["price"])
    lines = [head, "", f"Precio: {money(s['price'])} · MVRV {s['mvrv']:.2f}"]
    if zones:
        lines.append(f"Siguientes zonas: {zones}")
    if why.strip():
        lines += ["", h(why.strip())]
    if cfg.get("page_url"):
        lines += ["", f'<a href="{cfg["page_url"]}">Ver el indicador</a>']
    lines += ["", f"<i>{DISCLAIMER}</i>"]
    return "\n".join(lines)


def telegram(cfg, text):
    tok, chat = cfg.get("telegram_token"), cfg.get("telegram_chat")
    if not (tok and chat):
        return False
    try:
        msg = {"chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
        if cfg.get("telegram_thread"):          # tema del grupo con temas (forum)
            msg["message_thread_id"] = int(cfg["telegram_thread"])
        data = json.dumps(msg).encode()
        req = urllib.request.Request(f"https://api.telegram.org/bot{tok}/sendMessage", data=data, method="POST",
                                     headers={**UA, "Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=20).read()
        log("Telegram publicado en el canal")
        return True
    except Exception as e:  # noqa: BLE001  (no se loguea la URL: lleva el token)
        log(f"Telegram falló: {getattr(e, 'code', '')} {type(e).__name__}")
        return False


def event_message(kind, a, b, s):
    if kind == "up":
        return (f"BTC · Nivel {b}: {S.LEVEL_NAMES[b]}", GUIDE[b], "high" if b >= 2 else "default",
                "rotating_light" if b == 3 else "chart_with_downwards_trend")
    if kind == "hr":
        return ("BTC · Señal de calidad: Hash Ribbons", HR_GUIDE, "high", "pick")
    msg = (f"Llevamos {S.DOWN_DAYS} días por debajo del nivel {a}. "
           + ("Fuera de toda zona de compra: pausar acumulación." if b == 0 else f"Ahora nivel {b} ({S.LEVEL_NAMES[b]})."))
    return (f"BTC · Baja a nivel {b}", msg, "low", "arrow_up")


HISTORY = os.path.join(APP_DIR, "history.json")


def append_history(s):
    """Un registro por día para la página pública (weekly_update.py lo publica en prices.json).
    Creado inicialmente con seed_history.py; si no existe, arranca vacío."""
    try:
        h = load(HISTORY, {})
        r2 = lambda v: round(v, 2) if v else None
        h[s["date"]] = {"p": r2(s["price"]), "rp": r2(s["rp"]), "s200": r2(s["sma200w"]),
                        "lth": r2(s["lth"]), "lvl": s["level"], "hr": bool(s["hash_ribbons"])}
        tmp = HISTORY + ".tmp"
        with open(tmp, "w") as f:
            json.dump(dict(sorted(h.items())), f, separators=(",", ":"))
        os.replace(tmp, HISTORY)
    except Exception as e:  # noqa: BLE001
        log(f"history.json no se pudo actualizar: {e}")


# ---------------------------------------------------------------- main
def main():
    args = set(sys.argv[1:])
    cfg = load(CONFIG, {"macos": True})
    state = load(STATE, {})
    sig_state = state.get("signal") or S.new_state()

    if "--test" in args:
        notify(cfg, "BTC alertas · prueba", "Si ves esto, el canal funciona. ✅", tags="white_check_mark")
        return 0

    try:
        s = build_snapshot(state)
    except Exception as e:  # noqa: BLE001
        state["fail_count"] = state.get("fail_count", 0) + 1
        log(f"ERROR obteniendo datos ({state['fail_count']} seguidas): {e}")
        if state["fail_count"] == FAIL_ALERT_AFTER and "--dry-run" not in args:
            notify(cfg, "BTC alertas · datos caídos", f"{FAIL_ALERT_AFTER} corridas seguidas sin datos.\n{e}",
                   priority="default", tags="warning")
        if "--dry-run" not in args:
            save(STATE, state)
        return 1

    log(f"Nivel {s['level']} ({s['level_name']}) · precio {money(s['price'])} · MVRV {s['mvrv']:.3f} · "
        f"200w {money(s['sma200w'])} · LTH {money(s['lth'])} · Pi {s['pi_ratio']:.3f} · HR {s['hash_ribbons']} · "
        f"onchain {s['onchain_date']}")
    if s["bg_errors"]:
        log("Avisos BGeometrics: " + " | ".join(s["bg_errors"]))

    if "--dry-run" in args:
        print("\n" + body(s))
        ev = S.step(dict(sig_state), s["level"], s["hash_ribbons"])
        print(f"\nEventos que dispararía hoy: {ev or 'ninguno'}")
        print("\n--- Así se vería en Telegram (subida al nivel actual) ---\n"
              + public_text(cfg, "up", 0, max(s["level"], 1), s))
        return 0

    if "--telegram-preview" in args:   # publica en el canal el mensaje del nivel actual
        return 0 if telegram(cfg, public_text(cfg, "up", 0, max(s["level"], 1), s)) else 1

    if "--status" in args:
        notify(cfg, f"BTC · Estado: nivel {s['level']} ({s['level_name']})", body(s), payload={"snapshot": s})
    # señales: solo se avanza la máquina una vez por día
    if state.get("last_step_date") != s["date"]:
        for kind, a, b in S.step(sig_state, s["level"], s["hash_ribbons"]):
            title, headline, prio, tags = event_message(kind, a, b, s)
            notify(cfg, title, body(s, headline), priority=prio, tags=tags,
                   payload={"event": kind, "from": a, "to": b, "snapshot": s})
            telegram(cfg, public_text(cfg, kind, a, b, s))
        state["last_step_date"] = s["date"]

    # datos onchain viejos
    if s["onchain_age"] > STALE_DAYS and state.get("stale_alerted") != s["onchain_date"]:
        notify(cfg, "BTC alertas · onchain desactualizado",
               f"El último dato de BGeometrics es del {s['onchain_date']} ({s['onchain_age']} días). "
               "Los niveles de MVRV/LTH pueden estar desfasados.", tags="warning")
        state["stale_alerted"] = s["onchain_date"]

    # resumen semanal (lunes) para saber que sigue vivo
    today = dt.date.fromisoformat(s["date"])
    week = f"{today.isocalendar()[0]}-W{today.isocalendar()[1]}"
    if today.weekday() == 0 and state.get("last_weekly") != week and "--status" not in args:
        notify(cfg, f"BTC · Resumen semanal: nivel {s['level']}", body(s), priority="low", tags="calendar",
               payload={"event": "weekly", "snapshot": s})
        if cfg.get("telegram_weekly"):
            telegram(cfg, public_text(cfg, "weekly", None, None, s))
        state["last_weekly"] = week

    append_history(s)
    state.update({"signal": sig_state, "fail_count": 0, "last_run": dt.datetime.now().isoformat(timespec="seconds"),
                  "last_snapshot": s})
    save(STATE, state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
