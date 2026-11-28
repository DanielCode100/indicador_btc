# Zonas de compra de BTC

Indicador diario de zonas de compra de Bitcoin basado en datos onchain (MVRV, media de 200 semanas,
LTH realized price, Pi Cycle Bottom y Hash Ribbons).

- Corre todos los días a las 13:00 UTC con GitHub Actions (`.github/workflows/daily.yml`).
- Publica `levels.json` para la página: https://zonas-omega.vercel.app/
- Cuando el nivel cambia, avisa en Telegram.

| Nivel | Se activa |
|---|---|
| 1 · Acumular | MVRV < 1.2 o precio bajo la media de 200 semanas |
| 2 · Compra fuerte | MVRV < 1.0 (precio bajo el precio realizado) |
| 3 · Máxima convicción | Precio bajo el LTH realized price, MVRV < 0.9 o Pi Cycle Bottom |

Fuentes: BGeometrics (onchain, ~7 días de retraso), blockchain.info, Kraken.

Material educativo. No es asesoría financiera ni recomendación de compra.
