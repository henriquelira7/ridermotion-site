"""
Gera dados/radares-br.json a partir de um extrato do OpenStreetMap (.osm.pbf do Geofabrik).

Mesma regra que o app Rider Motion usava com a Overpass API:
  - nós com highway=speed_camera;
  - relações type=enforcement com enforcement=maxspeed/average_speed (velocidade) ou
    traffic_signals (avanço de sinal): os nós com papel "device" são os aparelhos.

Uso: python scripts/radares.py brazil-latest.osm.pbf dados/radares-br.json [--min 500]

Formato da saída (compacto, o app lê em src/features/nav/radars.ts):
  {"v": 1, "generated": "...", "attribution": "...", "count": N,
   "radars": [[id, lat, lon, maxspeed|null, direction|null, "s"|"r"], ...]}

Dados © colaboradores do OpenStreetMap, licença ODbL (o arquivo gerado também é ODbL).
"""

import argparse
import datetime as dt
import json
import re
import sys

import osmium

CARD = {
    "N": 0, "NNE": 22.5, "NE": 45, "ENE": 67.5, "E": 90, "ESE": 112.5, "SE": 135,
    "SSE": 157.5, "S": 180, "SSW": 202.5, "SW": 225, "WSW": 247.5, "W": 270,
    "WNW": 292.5, "NW": 315, "NNW": 337.5,
}


def parse_maxspeed(v):
    """'60', '60 km/h', '40 mph' -> km/h (inteiro)."""
    if not v:
        return None
    m = re.search(r"(\d+(?:\.\d+)?)\s*(mph)?", v, re.I)
    if not m:
        return None
    n = float(m.group(1))
    kmh = round(n * 1.609 if m.group(2) else n)
    return kmh if 5 <= kmh <= 200 else None


def parse_direction(v):
    if not v:
        return None
    try:
        return round(float(v) % 360, 1)
    except ValueError:
        return CARD.get(v.strip().upper())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pbf")
    ap.add_argument("out")
    ap.add_argument("--min", type=int, default=0, help="falha se achar menos radares que isso")
    args = ap.parse_args()

    # 1) relações de fiscalização: quais nós são aparelhos e de que tipo
    devices = {}  # node id -> {kind, maxspeed, direction}
    for rel in osmium.FileProcessor(args.pbf, osmium.osm.RELATION).with_filter(
        osmium.filter.TagFilter(("type", "enforcement"))
    ):
        enf = rel.tags.get("enforcement", "")
        if re.search(r"maxspeed|average_speed", enf):
            kind = "s"
        elif "traffic_signals" in enf:
            kind = "r"
        else:
            continue
        for m in rel.members:
            if m.type != "n" or m.role != "device":
                continue
            devices.setdefault(m.ref, {
                "kind": kind,
                "maxspeed": rel.tags.get("maxspeed"),
                "direction": rel.tags.get("direction"),
            })

    out = {}  # node id -> registro

    # 2) câmeras de velocidade marcadas direto no nó
    for n in osmium.FileProcessor(args.pbf, osmium.osm.NODE).with_filter(
        osmium.filter.TagFilter(("highway", "speed_camera"))
    ):
        if not n.location.valid():
            continue
        out[n.id] = [
            n.id,
            round(n.location.lat, 5),
            round(n.location.lon, 5),
            parse_maxspeed(n.tags.get("maxspeed")),
            parse_direction(n.tags.get("direction")),
            "s",
        ]

    # 3) aparelhos das relações (o nó pode não ter tag nenhuma)
    if devices:
        for n in osmium.FileProcessor(args.pbf, osmium.osm.NODE).with_filter(
            osmium.filter.IdFilter(devices.keys())
        ):
            if n.id not in devices or not n.location.valid():
                continue
            d = devices[n.id]
            prev = out.get(n.id)
            out[n.id] = [
                n.id,
                round(n.location.lat, 5),
                round(n.location.lon, 5),
                (prev[3] if prev and prev[3] is not None
                 else parse_maxspeed(d["maxspeed"] or n.tags.get("maxspeed"))),
                (prev[4] if prev and prev[4] is not None
                 else parse_direction(n.tags.get("direction") or d["direction"])),
                prev[5] if prev else d["kind"],
            ]

    radars = sorted(out.values(), key=lambda r: r[0])
    if len(radars) < args.min:
        print(f"Só {len(radars)} radares (mínimo {args.min}): não publica.", file=sys.stderr)
        sys.exit(1)

    data = {
        "v": 1,
        "generated": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "attribution": "© colaboradores do OpenStreetMap (ODbL)",
        "count": len(radars),
        "radars": radars,
    }
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    speed = sum(1 for r in radars if r[5] == "s")
    print(f"{len(radars)} radares ({speed} de velocidade, {len(radars) - speed} de sinal) -> {args.out}")


if __name__ == "__main__":
    main()
