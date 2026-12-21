"""
Gera dados/radares-br.json a partir do Pardal (https://github.com/Murkiriel/pardal), que junta
OpenStreetMap, DNIT, ANTT, PRF, Inmetro, DERs e prefeituras num arquivo só, com o sentido
fiscalizado já em graus (calculado pela geometria da via, não pela tag `direction` do OSM, que
na maioria das rodovias aponta o sentido contrário).

Uso:
  python scripts/radares.py dados/radares-br.json [--min 10000]
  python scripts/radares.py dados/radares-br.json --zip pardal-brasil-radares.zip   (arquivo local)

Formato da saída (compacto, o app lê em src/features/nav/radars.ts). Continua "v": 1 porque as
versões antigas do app recusam outro número; as colunas novas vêm no fim e são ignoradas por elas:
  {"v": 1, "generated": "...", "attribution": "...", "sources": "...", "count": N,
   "radars": [[id, lat, lon, maxspeed|null, direction|null, kind, source, end_lat|null, end_lon|null], ...]}
  kind: "s" velocidade (radar fixo ou lombada eletrônica), "r" avanço de sinal,
        "t" radar de trecho (velocidade média; o fim fica em end_lat/end_lon).
  O app antigo lê "t" como radar de velocidade no começo do trecho.

Só entram os radares ativos (active = 1: fora os desligados e os com aferição do Inmetro vencida).

Dados: ODbL 1.0 (base derivada do OpenStreetMap). Cite "© colaboradores do OpenStreetMap" e as
fontes do Pardal; o arquivo gerado também é ODbL.
"""

import argparse
import csv
import datetime as dt
import hashlib
import io
import json
import sys
import urllib.request
import zipfile

BASE = "https://github.com/Murkiriel/pardal/releases/latest/download/"
ZIP_NAME = "pardal-brasil-radares.zip"
CSV_NAME = "brasil/radares.csv"
KIND = {"FIXED": "s", "RED_LIGHT": "r", "SECTION": "t"}


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "ridermotion-site-radares"})
    with urllib.request.urlopen(req, timeout=180) as res:
        return res.read()


def download_zip():
    """Baixa o zip do Brasil e confere o sha256 contra o SHA256SUMS.txt da mesma release."""
    data = fetch(BASE + ZIP_NAME)
    sums = fetch(BASE + "SHA256SUMS.txt").decode("utf-8")
    want = next((ln.split()[0] for ln in sums.splitlines() if ln.strip().endswith(ZIP_NAME)), None)
    got = hashlib.sha256(data).hexdigest()
    if want and want.lower() != got:
        # a release pode ter trocado entre os dois downloads: tenta mais uma vez
        data = fetch(BASE + ZIP_NAME)
        got = hashlib.sha256(data).hexdigest()
        if want.lower() != got:
            sys.exit(f"sha256 não confere ({got} != {want}): não publica.")
    return data


def num(v, cast=float):
    v = (v or "").strip()
    if not v:
        return None
    try:
        return cast(float(v))
    except ValueError:
        return None


def license_sources(z):
    """Fontes listadas no LICENCA-DADOS.txt do pacote (para os créditos)."""
    try:
        txt = z.read("brasil/LICENCA-DADOS.txt").decode("utf-8", "replace")
    except KeyError:
        return ""
    for ln in txt.splitlines():
        if ln.startswith("Fontes dos radares"):
            return ln.split(":", 1)[1].strip().rstrip(".")
    return ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--zip", help="zip do Pardal já baixado (senão baixa a release mais nova)")
    ap.add_argument("--min", type=int, default=0, help="falha se achar menos radares que isso")
    args = ap.parse_args()

    data = open(args.zip, "rb").read() if args.zip else download_zip()
    z = zipfile.ZipFile(io.BytesIO(data))
    rows = csv.DictReader(io.StringIO(z.read(CSV_NAME).decode("utf-8")))

    out = {}
    for r in rows:
        if (r.get("active") or "").strip() != "1":
            continue
        kind = KIND.get((r.get("kind") or "").strip())
        lat, lon = num(r.get("lat")), num(r.get("lng"))
        if kind is None or lat is None or lon is None:
            continue
        if abs(lat) > 90 or abs(lon) > 180:
            continue
        lat, lon = round(lat, 5), round(lon, 5)
        limit = num(r.get("limit_kmh"), int)
        if limit is not None and not 5 <= limit <= 200:
            limit = None
        direction = num(r.get("direction_deg"), int)
        if direction is not None:
            direction %= 360
        end_lat, end_lon = num(r.get("end_lat")), num(r.get("end_lng"))
        if kind != "t" or end_lat is None or end_lon is None:
            end_lat = end_lon = None
        else:
            end_lat, end_lon = round(end_lat, 5), round(end_lon, 5)
        # id estável entre gerações: posição + tipo (o Pardal não traz id próprio)
        rid = f"{lat:.5f}_{lon:.5f}_{kind}"
        if direction is not None:
            rid += f"_{direction}"
        out[rid] = [rid, lat, lon, limit, direction, kind,
                    (r.get("source") or "").strip(), end_lat, end_lon]

    radars = sorted(out.values(), key=lambda x: (x[1], x[2]))
    if len(radars) < args.min:
        sys.exit(f"Só {len(radars)} radares (mínimo {args.min}): não publica.")

    result = {
        "v": 1,
        "generated": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "attribution": "© colaboradores do OpenStreetMap; Pardal (ODbL 1.0)",
        "sources": license_sources(z),
        "count": len(radars),
        "radars": radars,
    }
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, separators=(",", ":"))
    by = {k: sum(1 for x in radars if x[5] == k) for k in ("s", "r", "t")}
    print(f"{len(radars)} radares (velocidade {by['s']}, sinal {by['r']}, trecho {by['t']}) -> {args.out}")


if __name__ == "__main__":
    main()
