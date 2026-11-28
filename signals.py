"""Núcleo de cálculo de las señales de compra de BTC.

Solo librería estándar: lo usan tanto la alerta diaria (alert.py, corre con launchd)
como la validación histórica (validate.py). Lo que se valida es exactamente lo que alerta.

Todas las series son listas diarias alineadas (mismo largo, un valor por día, None si falta).
Las series onchain (rp, lth) deben venir ya con el retraso real de la fuente (~7 días).

Niveles (ver indicadores-2026-11-19.md):
  0  Sin señal
  1  Acumular            MVRV < 1.2  ó  precio < media 200 semanas
  2  Compra fuerte       MVRV < 1.0  (precio < precio realizado)
  3  Máxima convicción   precio < LTH realized price  ó  MVRV < 0.9  ó  Pi Cycle Bottom
  + bandera Hash Ribbons: fin de capitulación minera con impulso de precio (ventana de 14 días)
"""

MVRV_L1 = 1.2
MVRV_L2 = 1.0
MVRV_L3 = 0.9
SMA_200W = 1400          # 200 semanas en días
PI_SMA, PI_EMA, PI_MULT = 471, 150, 0.745
HR_FAST, HR_SLOW = 30, 60
HR_WAIT, HR_WINDOW = 30, 14

LEVEL_NAMES = {0: "Sin señal", 1: "Acumular", 2: "Compra fuerte", 3: "Máxima convicción"}


def sma(xs, n):
    """Media móvil simple; None hasta tener n valores consecutivos no nulos."""
    out, s, cnt = [None] * len(xs), 0.0, 0
    for i, x in enumerate(xs):
        if x is None:
            s, cnt = 0.0, 0
            continue
        s += x
        cnt += 1
        if cnt > n:
            s -= xs[i - n]
            cnt = n
        if cnt == n:
            out[i] = s / n
    return out


def ema(xs, span):
    """EMA estilo pandas ewm(span, adjust=False), sembrada en el primer valor."""
    a = 2 / (span + 1)
    out, e = [None] * len(xs), None
    for i, x in enumerate(xs):
        if x is None:
            out[i] = e
            continue
        e = x if e is None else a * x + (1 - a) * e
        out[i] = e
    return out


def hash_ribbons(price, hashrate):
    """Señal de compra Hash Ribbons por día (True/False).
    Capitulación: SMA30 del hashrate < SMA60. Al terminar (cruce al alza), se espera
    hasta 30 días a que el precio tenga impulso (SMA10 > SMA20); ahí se abre una
    ventana de compra de 14 días. Se desplaza 1 día (el hashrate se publica con retraso).
    """
    n = len(price)
    h30, h60 = sma(hashrate, HR_FAST), sma(hashrate, HR_SLOW)
    p10, p20 = sma(price, 10), sma(price, 20)
    cap = [h30[i] is not None and h60[i] is not None and h30[i] < h60[i] for i in range(n)]
    sig = [False] * n
    pending = None
    for i in range(n):
        if i > 0 and cap[i - 1] and not cap[i]:
            pending = i
        if pending is not None:
            if i - pending > HR_WAIT:
                pending = None
            elif p10[i] is not None and p20[i] is not None and p10[i] > p20[i]:
                for j in range(i, min(n, i + HR_WINDOW)):
                    sig[j] = True
                pending = None
    return [False] + sig[:-1], cap


def compute(price, rp, lth, hashrate):
    """Devuelve una lista de dicts (uno por día) con indicadores, condiciones y nivel."""
    n = len(price)
    s200 = sma(price, SMA_200W)
    pi_s = sma(price, PI_SMA)
    pi_e = ema(price, PI_EMA)
    hr, cap = hash_ribbons(price, hashrate)
    out = []
    for i in range(n):
        p = price[i]
        mvrv = p / rp[i] if p is not None and rp[i] else None
        pi = pi_e[i] / (pi_s[i] * PI_MULT) if pi_e[i] is not None and pi_s[i] else None
        c = {
            "mvrv_l1": mvrv is not None and mvrv < MVRV_L1,
            "below_200w": s200[i] is not None and p is not None and p < s200[i],
            "mvrv_l2": mvrv is not None and mvrv < MVRV_L2,
            "mvrv_l3": mvrv is not None and mvrv < MVRV_L3,
            "below_lth": lth[i] is not None and p is not None and p < lth[i],
            "pi_bottom": pi is not None and pi < 1,
        }
        if c["below_lth"] or c["mvrv_l3"] or c["pi_bottom"]:
            level = 3
        elif c["mvrv_l2"]:
            level = 2
        elif c["mvrv_l1"] or c["below_200w"]:
            level = 1
        else:
            level = 0
        out.append({
            "price": p, "rp": rp[i], "lth": lth[i], "mvrv": mvrv,
            "sma200w": s200[i], "pi_ratio": pi, "pi_line": pi_s[i] * PI_MULT if pi_s[i] else None,
            "pi_ema": pi_e[i], "hash_ribbons": hr[i], "miner_capitulation": cap[i - 1] if i else False,
            "cond": c, "level": level,
        })
    return out


DOWN_DAYS = 10   # días seguidos por debajo del nivel avisado antes de avisar que se salió


def new_state():
    return {"alerted_level": 0, "down_days": 0, "hr_prev": False}


def step(state, level, hr):
    """Máquina de estados de avisos. Muta `state` y devuelve la lista de eventos del día.
    - 'up':   el nivel sube por encima del último avisado (aviso inmediato)
    - 'down': el nivel lleva DOWN_DAYS días por debajo del último avisado (evita avisos por ruido)
    - 'hr':   se abre una ventana de compra de Hash Ribbons estando en nivel >= 1
    """
    ev = []
    if level > state["alerted_level"]:
        ev.append(("up", state["alerted_level"], level))
        state["alerted_level"], state["down_days"] = level, 0
    elif level < state["alerted_level"]:
        state["down_days"] += 1
        if state["down_days"] >= DOWN_DAYS:
            ev.append(("down", state["alerted_level"], level))
            state["alerted_level"], state["down_days"] = level, 0
    else:
        state["down_days"] = 0
    if hr and not state["hr_prev"] and level >= 1:
        ev.append(("hr", level, level))
    state["hr_prev"] = bool(hr)
    return ev


def price_for(rp, lth, s200):
    """Precios que activan cada condición (para el mensaje)."""
    return {
        "MVRV 1.2": rp * MVRV_L1 if rp else None,
        "200w SMA": s200,
        "MVRV 1.0": rp * MVRV_L2 if rp else None,
        "LTH RP": lth,
        "MVRV 0.9": rp * MVRV_L3 if rp else None,
    }
