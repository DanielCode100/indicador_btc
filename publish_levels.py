"""Publica levels.json para la página pública y revisa la salud de la corrida.

Lee data/history.json (que alert.py actualiza cada día) y escribe levels.json en la raíz del repo:
una fila por semana ISO (último dato de cada semana) + el día más reciente, y el estado de hoy.
Mismo formato que el bloque btc_levels que antes iba en prices.json.

Sale con código 1 si la corrida quedó en mal estado (sin datos de hoy u onchain desactualizado),
para que GitHub Actions marque el job en rojo y mande el correo de falla. Solo librería estándar.
"""
import datetime as dt
import json
import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, "data")
STALE_DAYS = 12


def main():
    h = json.load(open(os.path.join(DATA, "history.json")))
    days = sorted(h)
    weekly = {}
    for d in days:
        y, w, _ = dt.date.fromisoformat(d).isocalendar()
        weekly[(y, w)] = d
    pick = sorted(weekly.values())
    if pick[-1] != days[-1]:
        pick.append(days[-1])
    rows = [[d, h[d]["p"], h[d]["rp"], h[d]["s200"], h[d]["lth"], h[d]["lvl"], int(h[d]["hr"])] for d in pick]
    out = {
        "updated": days[-1],
        "fields": ["fecha", "precio", "precio_realizado", "media_200_semanas", "lth_realized_price", "nivel", "hash_ribbons"],
        "rows": rows,
        "current": {"fecha": days[-1], **h[days[-1]]},
    }
    with open(os.path.join(ROOT, "levels.json"), "w") as f:
        json.dump(out, f, separators=(",", ":"))
    print(f"levels.json: {len(rows)} filas, último dato {days[-1]} (nivel {h[days[-1]]['lvl']})")

    problems = []
    today = dt.datetime.now(dt.timezone.utc).date()
    if (today - dt.date.fromisoformat(days[-1])).days > 1:
        problems.append(f"el último dato es del {days[-1]}: la alerta no pudo calcular hoy")
    snap = json.load(open(os.path.join(DATA, "state.json"))).get("last_snapshot") or {}
    if snap.get("onchain_age", 0) > STALE_DAYS:
        problems.append(f"onchain de BGeometrics con {snap['onchain_age']} días de retraso")
    for p in problems:
        print(f"::error::{p}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
