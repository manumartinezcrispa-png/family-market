"""Actualiza valuacion.json con datos públicos de mercado:
tasas del Tesoro de EE.UU., spreads de crédito (FRED), cierres de ETF
de referencia (Finnhub) y tipo de cambio libra/dólar (Frankfurter).
Las cuotas de fondos y los gilts NO se tocan acá.
Si un dato falla o no pasa los controles, se deja lo que había."""
import csv, io, json, os, sys, time, urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

ARCHIVO = "valuacion.json"
BASE = "2026-11-24"          # fecha base de los reportes: nunca se borra ni se pisa
MAX_FECHAS = 25
ETFS = ["VCLT", "VCIT", "HYG", "EMB", "EMHY", "IGOV", "AOR", "XLK", "GDX",
        "VTV", "PFF", "PYLD", "IWF", "XLV", "ACWI"]
PLAZOS = {"1": "1 Yr", "2": "2 Yr", "3": "3 Yr", "5": "5 Yr", "7": "7 Yr",
          "10": "10 Yr", "20": "20 Yr", "30": "30 Yr"}
SPREADS = {"ig": "BAMLC0A0CM", "hy": "BAMLH0A0HYM2", "em": "BAMLEMCBPIOAS"}
NY = ZoneInfo("America/New_York")
UA = "Mozilla/5.0 (family-market datos; GitHub Actions)"
problemas = []


def bajar(url, intentos=3):
    for i in range(intentos):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read().decode("utf-8-sig")
        except Exception as e:  # noqa: BLE001
            err = e
            time.sleep(3 * (i + 1))
    raise RuntimeError(f"{url.split('?')[0]}: {err}")


def num(x):
    try:
        v = float(str(x).strip())
    except ValueError:
        return None
    return v


def tesoro():
    """{fecha ISO: {"1":..,...,"30":..}} del mes actual y el anterior."""
    hoy = datetime.now(NY).date()
    meses = {hoy.strftime("%Y%m"), (hoy.replace(day=1) - timedelta(days=1)).strftime("%Y%m")}
    out = {}
    for m in sorted(meses):
        url = ("https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
               f"daily-treasury-rates.csv/all/{m}?type=daily_treasury_yield_curve"
               f"&field_tdr_date_value_month={m}&page&_format=csv")
        for fila in csv.DictReader(io.StringIO(bajar(url))):
            try:
                f = datetime.strptime(fila["Date"].strip(), "%m/%d/%Y").date().isoformat()
            except (KeyError, ValueError):
                continue
            t = {k: num(fila.get(col, "")) for k, col in PLAZOS.items()}
            if all(v is not None and 0 < v < 15 for v in t.values()):
                out[f] = t
    return out


def fred(serie):
    """Lista ordenada [(fecha, valor)] de una serie de FRED."""
    txt = bajar(f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={serie}")
    filas = list(csv.reader(io.StringIO(txt)))
    out = []
    for fila in filas[1:]:
        if len(fila) < 2:
            continue
        v = num(fila[1])
        if v is not None and 0 < v < 30:
            out.append((fila[0].strip(), v))
    out.sort()
    return out


def ultimo_hasta(serie, fecha):
    val = None
    for f, v in serie:
        if f <= fecha:
            val = v
        else:
            break
    return val


def recortar(d):
    fechas = sorted(d)
    quedan = set(fechas[-MAX_FECHAS:])
    if BASE in d:
        quedan.add(BASE)
    return {f: d[f] for f in fechas if f in quedan}


def main():
    with open(ARCHIVO, encoding="utf-8") as fh:
        val = json.load(fh)
    for k in ("navs", "tasas", "etf", "gilts", "gbp"):
        val.setdefault(k, {})
    cambios = 0

    # --- Tasas del Tesoro + spreads -------------------------------------
    try:
        curva = tesoro()
    except Exception as e:  # noqa: BLE001
        curva = {}
        problemas.append(f"Tesoro: {e}")
    series = {}
    for k, s in SPREADS.items():
        try:
            series[k] = fred(s)
        except Exception as e:  # noqa: BLE001
            problemas.append(f"FRED {k}: {e}")
    hoy = datetime.now(NY).date()
    reciente = (hoy - timedelta(days=7)).isoformat()
    for f in sorted(set(curva) | set(val["tasas"])):
        if f == BASE and f in val["tasas"]:
            continue
        actual = val["tasas"].get(f)
        if actual is None and f not in curva:
            continue
        if actual is not None and f < reciente:
            continue  # fechas viejas quedan como están
        if len(series) < 3:
            continue  # sin los tres spreads no se agrega ni se toca nada
        nueva = {"t": (actual or {}).get("t") or curva.get(f)}
        for k in SPREADS:
            nueva[k] = ultimo_hasta(series[k], f)
        if nueva["t"] and all(nueva[k] is not None for k in SPREADS):
            if nueva != actual:
                val["tasas"][f] = nueva
                cambios += 1

    # --- ETF de referencia (Finnhub) -------------------------------------
    token = os.environ.get("FINNHUB_TOKEN", "").strip()
    if not token:
        problemas.append("Finnhub: falta el secreto FINNHUB_TOKEN")
    else:
        previos = {}
        for f in sorted(val["etf"]):
            previos.update(val["etf"][f])
        for sym in ETFS:
            q = None
            for intento in range(2):
                try:
                    q = json.loads(bajar(f"https://finnhub.io/api/v1/quote?symbol={sym}&token={token}", 1))
                    break
                except Exception as e:  # noqa: BLE001
                    q = None
                    if intento == 0:
                        time.sleep(20)  # posible límite de uso
                    else:
                        problemas.append(f"Finnhub {sym}: {str(e).replace(token, '***')}")
            time.sleep(1.2)
            if not q:
                continue
            c, t = num(q.get("c")), q.get("t") or 0
            if not c or c <= 0 or not t:
                problemas.append(f"Finnhub {sym}: sin dato")
                continue
            prev = previos.get(sym)
            if prev and abs(c / prev - 1) > 0.2:
                problemas.append(f"Finnhub {sym}: {c} difiere más de 20% de {prev}, no se carga")
                continue
            f = datetime.fromtimestamp(int(t), tz=timezone.utc).astimezone(NY).date().isoformat()
            if f < reciente:
                problemas.append(f"Finnhub {sym}: cierre viejo ({f}), no se carga")
                continue
            if f == BASE and sym in val["etf"].get(BASE, {}):
                continue
            if val["etf"].get(f, {}).get(sym) != c:
                val["etf"].setdefault(f, {})[sym] = c
                cambios += 1

    # --- Libra / dólar (Frankfurter) -------------------------------------
    try:
        fx = json.loads(bajar("https://api.frankfurter.dev/v1/latest?from=GBP&to=USD"))
        r, f = num(fx["rates"]["USD"]), fx["date"]
        if r and 0.8 < r < 2.2 and not (f == BASE and BASE in val["gbp"]):
            if val["gbp"].get(f) != r:
                val["gbp"][f] = r
                cambios += 1
    except Exception as e:  # noqa: BLE001
        problemas.append(f"Frankfurter: {e}")

    for k in ("tasas", "etf", "gilts", "gbp"):
        val[k] = recortar(val[k])

    if cambios:
        art = timezone(timedelta(hours=-3))
        val["actualizado"] = datetime.now(art).replace(microsecond=0).isoformat()
        with open(ARCHIVO, "w", encoding="utf-8") as fh:
            json.dump(val, fh, ensure_ascii=False, indent=1)
    print(f"Cambios: {cambios}")
    print(f"Tasas hasta: {max(val['tasas']) if val['tasas'] else '-'} | "
          f"ETF hasta: {max(val['etf']) if val['etf'] else '-'} | "
          f"Libra hasta: {max(val['gbp']) if val['gbp'] else '-'}")
    for p in problemas:
        print("PROBLEMA:", p)
    # Falla el job solo si no se pudo bajar nada de nada.
    if problemas and not cambios and len(problemas) >= 5:
        sys.exit(1)


if __name__ == "__main__":
    main()
