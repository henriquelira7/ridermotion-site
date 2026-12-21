"""
Robô "Dados da estrada": monta um arquivo por estado com o que o app Rider Motion avisa na via,
além dos radares (que ficam em dados/radares-br.json, scripts/radares.py).

Fontes:
  - Pardal (github.com/Murkiriel/pardal, ODbL 1.0), pacote de cada UF na release mais nova:
    lombadas, pontos de atenção (passagem de nível, curva/cruzamento perigoso, animais, escola,
    queda de barreira, outros perigos), pedágios, trechos de radar portátil da PRF, trechos com
    buracos (ICM do DNIT) e os limites de velocidade como trechos de via.
    (Os trechos com acidentes de moto existem no Pardal, mas não entram: decisão do usuário.)
  - ANTT (dados.antt.gov.br, CC-BY): placas de proibido ultrapassar das rodovias concedidas.
    O site da ANTT costuma recusar servidores de fora do Brasil (como os do GitHub): quando não
    responde, vale a última cópia publicada na release (antt.json, --antt-cache).

Só refaz o estado cujos dados mudaram: compara a assinatura (sha256 dos arquivos do Pardal no
catalogo.json + data das planilhas da ANTT) com o índice publicado na última vez.

Uso:
  python scripts/estrada.py SAIDA/ [--prev URL_OU_ARQUIVO_DO_INDICE] [--uf RN,PB] [--force]
                             [--antt-cache URL_OU_ARQUIVO_DO_ANTT_JSON]
Saída em SAIDA/: indice.json (sempre) e <UF>.json só dos estados que mudaram; o workflow publica
esses arquivos como anexos da release "estrada" do repositório do site (fora do histórico do git).

Formato de <UF>.json (o app lê em src/features/roadinfo/data.ts):
  {"v":1, "uf":"RN", "generated":"...", "tile":0.05,
   "tiles": [["<ty>:<tx>", {"b":[...], "h":[...], "t":[...], "p":[...], "x":[...], "n":[...],
                            "l":[...]}], ...]}
  Coordenadas em inteiros de 1e-5 grau. Linhas: [lon0, lat0, dlon1, dlat1, ...] (diferenças).
  b lombadas      [lat, lon, tipo]            tipo: B lombada, T faixa elevada, R sonorizador
  h atenção       [lat, lon, tipo]            L passagem de nível, C curva, J cruzamento,
                                              A animais, S escola, F queda de barreira, H perigo
  t pedágios      [lat, lon, tipo, nome]      P praça, F free flow
  p buracos       [nível, rodovia, linha]     nível 1 ruim, 2 péssimo; linha no sentido do trânsito
  x radar portát. [rodovia, linha]            vale nos dois sentidos
  n proib. ultr.  [lat, lon, rumo, metros, rodovia]   começo do trecho, no sentido do trânsito
  l limites       [km/h, estimado 0/1, rumo|null, linha]   trechos de até ~1 km
Um elemento de linha fica no quadrado do seu ponto do meio; o app lê o quadrado e os vizinhos.
"""

import argparse
import csv
import datetime as dt
import hashlib
import io
import json
import math
import re
import sys
import urllib.request
import zipfile
from pathlib import Path

PARDAL = "https://github.com/Murkiriel/pardal/releases/latest/download/"
CKAN = "https://dados.antt.gov.br/api/3/action/package_show?id="
TILE = 0.05
E5 = 100000
CHUNK_M = 1000  # trechos de linha mais longos são cortados (o app acha o trecho pelo quadrado)
PARDAL_KEYS = ("bumps", "hazards", "tolls", "portable_radar", "potholes", "limit_lines")
UFS = "AC AL AM AP BA CE DF ES GO MA MG MS MT PA PB PE PI PR RJ RN RO RR RS SC SE SP TO".split()

BUMP = {"BUMP": "B", "HUMP": "B", "CUSHION": "B", "UNSPECIFIED": "B", "TABLE": "T", "RUMBLE_STRIP": "R"}
HAZARD = {"LEVEL_CROSSING": "L", "CURVE": "C", "DANGEROUS_JUNCTION": "J", "ANIMAL_CROSSING": "A",
          "SCHOOL_ZONE": "S", "FALLING_ROCKS": "F", "HAZARD": "H"}
TOLL = {"PLAZA": "P", "FREE_FLOW": "F"}
CARDINAL = {"Norte": 0, "Nordeste": 45, "Leste": 90, "Sudeste": 135, "Sul": 180,
            "Sudoeste": 225, "Oeste": 270, "Noroeste": 315}


def fetch(url, timeout=300):
    req = urllib.request.Request(url, headers={"User-Agent": "ridermotion-site-estrada"})
    with urllib.request.urlopen(req, timeout=timeout) as res:
        return res.read()


def fetch_json(url):
    return json.loads(fetch(url).decode("utf-8"))


# ------------------------------------------------------------------ geometria

def dist_m(lat1, lon1, lat2, lon2):
    r = 6371000
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1, math.sqrt(a)))


def bearing(lat1, lon1, lat2, lon2):
    y = math.sin(math.radians(lon2 - lon1)) * math.cos(math.radians(lat2))
    x = (math.cos(math.radians(lat1)) * math.sin(math.radians(lat2))
         - math.sin(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.cos(math.radians(lon2 - lon1)))
    return (math.degrees(math.atan2(y, x)) + 360) % 360


def angle_diff(a, b):
    d = abs(a - b) % 360
    return 360 - d if d > 180 else d


def parse_wkt(wkt):
    """LINESTRING(lng lat, ...) -> [(lat, lon), ...]"""
    m = re.search(r"\(([^()]*)\)", wkt or "")
    if not m:
        return []
    pts = []
    for pair in m.group(1).split(","):
        xy = pair.split()
        if len(xy) >= 2:
            try:
                pts.append((float(xy[1]), float(xy[0])))
            except ValueError:
                pass
    return pts


def chunks(pts, max_m=CHUNK_M):
    """Corta a linha em pedaços de até max_m (o último ponto de um é o primeiro do outro)."""
    out, cur, acc = [], [pts[0]], 0.0
    for a, b in zip(pts, pts[1:]):
        acc += dist_m(a[0], a[1], b[0], b[1])
        cur.append(b)
        if acc >= max_m:
            out.append(cur)
            cur, acc = [b], 0.0
    if len(cur) >= 2:
        out.append(cur)
    return out


def enc_line(pts):
    """[(lat, lon)] -> [lon0, lat0, dlon, dlat, ...] em 1e-5 grau, sem pontos repetidos."""
    out, plon, plat = [], None, None
    for lat, lon in pts:
        x, y = round(lon * E5), round(lat * E5)
        if plon is None:
            out += [x, y]
        elif x != plon or y != plat:
            out += [x - plon, y - plat]
        else:
            continue
        plon, plat = x, y
    return out


def tile_key(lat, lon):
    return f"{math.floor(lat / TILE)}:{math.floor(lon / TILE)}"


def mid(pts):
    return pts[len(pts) // 2]


def num(v):
    v = (v or "").strip().replace(",", ".")
    try:
        return float(v) if v else None
    except ValueError:
        return None


# ------------------------------------------------------------------ ANTT

def antt_resource(dataset, want_name, fmt):
    """Recurso mais novo do conjunto da ANTT cujo nome contém want_name (o arquivo muda todo mês)."""
    res = fetch_json(CKAN + dataset)["result"]["resources"]
    cands = [r for r in res if want_name.lower() in (r.get("name") or "").lower()
             and (r.get("format") or "").upper() == fmt]
    if not cands:
        raise RuntimeError(f"ANTT: recurso '{want_name}' ({fmt}) não achado em {dataset}")
    cands.sort(key=lambda r: r.get("last_modified") or r.get("created") or "")
    return cands[-1]


def load_antt():
    """(proibido ultrapassar por UF, assinatura)."""
    nop_r = antt_resource("sinalizacao", "Proibido Ultrapassar", "CSV")
    sig = f"{nop_r['url']}|{nop_r.get('last_modified')}"

    nopass = {}
    raw = fetch(nop_r["url"])
    text = raw.decode("utf-8") if raw[:3] == b"\xef\xbb\xbf" or _is_utf8(raw) else raw.decode("latin-1")
    for r in csv.DictReader(io.StringIO(text.lstrip("\ufeff")), delimiter=";"):
        if (r.get("situacao") or "").strip() != "Ativo":
            continue
        k1, k2 = num(r.get("km_m_inicio")), num(r.get("km_m_final"))
        p1 = (num(r.get("latitude_inicio")), num(r.get("longitude_inicio")))
        p2 = (num(r.get("latitude_final")), num(r.get("longitude_final")))
        if None in (k1, k2) or None in p1 or None in p2:
            continue
        length = abs(k2 - k1) * 1000
        if length < 50:
            continue
        # o trânsito anda no sentido do km (Crescente) ou ao contrário (Decrescente)
        crescente = (r.get("sentido") or "").strip().startswith("Cresc")
        start, end = (p1, p2) if (k2 > k1) == crescente else (p2, p1)
        head = bearing(*start, *end) if dist_m(*start, *end) > 30 else None
        card = CARDINAL.get((r.get("direcao") or "").strip())
        if head is None:
            head = card
        elif card is not None and angle_diff(head, card) > 100:
            # a coordenada contradiz a direção da placa: vale a direção da placa
            head = card
        if head is None:
            continue
        uf = (r.get("uf") or "").strip().upper()
        nopass.setdefault(uf, []).append(
            [round(start[0] * E5), round(start[1] * E5), round(head), round(length),
             (r.get("rodovia") or "").strip()])

    return nopass, hashlib.sha256(sig.encode()).hexdigest()[:16]


def load_antt_cached(out, cache_src):
    """ANTT ao vivo; se o site dela não responder, a última cópia publicada (antt.json)."""
    try:
        nopass, sig = load_antt()
        (out / "antt.json").write_text(
            json.dumps({"sig": sig, "nopass": nopass}, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8")
        print(f"ANTT ao vivo: {sum(map(len, nopass.values()))} trechos de proibido ultrapassar")
        return nopass, sig
    except Exception as e:
        print(f"ANTT não respondeu ao robô ({e}); usando a cópia anterior.")
    if not cache_src:
        raise RuntimeError("ANTT indisponível e sem cópia anterior (--antt-cache)")
    c = fetch_json(cache_src) if re.match(r"https?://", cache_src) else json.loads(
        Path(cache_src).read_text(encoding="utf-8"))
    return c["nopass"], c["sig"]


def _is_utf8(b):
    try:
        b.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


# ------------------------------------------------------------------ Pardal

def pardal_sig(entry):
    parts = [entry.get(k, {}).get("sha256", "") for k in PARDAL_KEYS if isinstance(entry.get(k), dict)]
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]


def read_csv(z, uf, name):
    path = f"{uf}/{name}"
    if path not in z.namelist():
        return []
    return list(csv.DictReader(io.StringIO(z.read(path).decode("utf-8"))))


def build_uf(uf, zbytes, nopass):
    z = zipfile.ZipFile(io.BytesIO(zbytes))
    tiles = {}

    def put(lat, lon, key, item):
        tiles.setdefault(tile_key(lat, lon), {}).setdefault(key, []).append(item)

    counts = {}
    for r in read_csv(z, uf, "lombadas.csv"):
        lat, lon, k = num(r["lat"]), num(r["lng"]), BUMP.get(r.get("kind", ""), "B")
        if lat is None or lon is None:
            continue
        put(lat, lon, "b", [round(lat * E5), round(lon * E5), k])
        counts["b"] = counts.get("b", 0) + 1
    for r in read_csv(z, uf, "pontos_atencao.csv"):
        k = HAZARD.get(r.get("kind", ""))
        lat, lon = num(r["lat"]), num(r["lng"])
        if k is None or lat is None or lon is None:
            continue
        put(lat, lon, "h", [round(lat * E5), round(lon * E5), k])
        counts["h"] = counts.get("h", 0) + 1
    for r in read_csv(z, uf, "pedagios.csv"):
        lat, lon = num(r["lat"]), num(r["lng"])
        if lat is None or lon is None:
            continue
        put(lat, lon, "t", [round(lat * E5), round(lon * E5), TOLL.get(r.get("kind", ""), "P"),
                            (r.get("name") or "").strip()])
        counts["t"] = counts.get("t", 0) + 1
    for r in read_csv(z, uf, "buracos.csv"):
        pts = parse_wkt(r.get("wkt"))
        if len(pts) < 2:
            continue
        level = 2 if r.get("level") == "VERY_BAD" else 1
        for c in chunks(pts):
            put(*mid(c), "p", [level, (r.get("road") or "").strip(), enc_line(c)])
            counts["p"] = counts.get("p", 0) + 1
    for r in read_csv(z, uf, "radar_portatil.csv"):
        pts = parse_wkt(r.get("wkt"))
        if len(pts) < 2:
            continue
        for c in chunks(pts):
            put(*mid(c), "x", [(r.get("road") or "").strip(), enc_line(c)])
            counts["x"] = counts.get("x", 0) + 1
    for r in read_csv(z, uf, "limites_trechos.csv"):
        pts = parse_wkt(r.get("wkt"))
        lim = num(r.get("limit_kmh"))
        if len(pts) < 2 or lim is None or not 5 <= lim <= 150:
            continue
        d = num(r.get("direction_deg"))
        # sem sentido próprio, mas mão única: o sentido é o do desenho (vale só nele)
        if d is None and (r.get("oneway") or "") == "1":
            d = -1
        est = 1 if (r.get("estimated") or "") == "1" else 0
        for c in chunks(pts):
            dd = d
            if dd == -1:
                dd = round(bearing(*c[0], *c[-1]))
            put(*mid(c), "l", [int(lim), est, None if dd is None else int(dd) % 360, enc_line(c)])
            counts["l"] = counts.get("l", 0) + 1
    for item in nopass.get(uf, []):
        put(item[0] / E5, item[1] / E5, "n", item)
        counts["n"] = counts.get("n", 0) + 1

    return {
        "v": 1,
        "uf": uf,
        "generated": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "tile": TILE,
        "tiles": sorted(tiles.items()),
    }, counts


# ------------------------------------------------------------------ principal

def load_prev(src):
    if not src:
        return {}
    try:
        if re.match(r"https?://", src):
            return fetch_json(src)
        return json.loads(Path(src).read_text(encoding="utf-8"))
    except Exception as e:  # primeira vez, ou release ainda sem índice
        print(f"Sem índice anterior ({e}): gera todos os estados.")
        return {}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--prev", help="índice publicado antes (URL ou arquivo)")
    ap.add_argument("--uf", help="só estes estados (ex.: RN,PB)")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--antt-cache", help="antt.json publicado antes (URL ou arquivo)")
    args = ap.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    prev = load_prev(args.prev)
    prev_ufs = prev.get("ufs", {}) if prev.get("v") == 1 else {}

    catalog = fetch_json(PARDAL + "catalogo.json")
    nopass, antt_sig = load_antt_cached(out, args.antt_cache)
    only = set(args.uf.upper().split(",")) if args.uf else None

    index = {
        "v": 1,
        "generated": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "attribution": "Pardal (ODbL 1.0): © colaboradores do OpenStreetMap, DNIT, PRF, ANTT; "
                       "ANTT – Dados Abertos (CC-BY)",
        "pardal_built_at": catalog.get("built_at"),
        "ufs": {},
    }
    changed = []
    for uf in UFS:
        entry = catalog.get("ufs", {}).get(uf)
        if not entry:
            print(f"{uf}: fora do catálogo do Pardal")
            if uf in prev_ufs:
                index["ufs"][uf] = prev_ufs[uf]
            continue
        sig = f"{pardal_sig(entry)}-{antt_sig}"
        old = prev_ufs.get(uf)
        skip = (only is not None and uf not in only) or (
            not args.force and old is not None and old.get("sig") == sig)
        if skip and old is not None:
            index["ufs"][uf] = old
            continue
        if skip:
            continue
        zbytes = fetch(PARDAL + f"pardal-{uf}.zip")
        data, counts = build_uf(uf, zbytes, nopass)
        body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        (out / f"{uf}.json").write_bytes(body)
        index["ufs"][uf] = {
            "name": entry.get("name"),
            "bbox": entry.get("bbox"),  # [sul, oeste, norte, leste]
            "sig": sig,
            "sha256": hashlib.sha256(body).hexdigest(),
            "bytes": len(body),
            "counts": counts,
            "generated": data["generated"],
        }
        changed.append(uf)
        print(f"{uf}: {len(body) / 1e6:.1f} MB {counts}")

    (out / "indice.json").write_text(
        json.dumps(index, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    (out / "mudaram.txt").write_text("\n".join(changed), encoding="utf-8")
    print(f"{len(changed)} estado(s) refeito(s): {' '.join(changed) or 'nenhum'}")


if __name__ == "__main__":
    sys.exit(main())
