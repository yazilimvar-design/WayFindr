#!/usr/bin/env python3
"""Türkiye road-safety data: speed cameras, speed bumps, fuel stations, speed limits.

Reads an OpenStreetMap extract (Geofabrik turkey-latest.osm.pbf, see tr-map.yml) and writes ONE small binary file a client
reads directly, a few cells at a time, with no internet (the public Overpass servers it used before are overloaded).

Format "TRS1" (big-endian; varint = LEB128, zz = zigzag varint; coordinates = degrees * 1e5 as integers):

  4s magic "TRS1" | u32 date YYYYMMDD | u32 cells
  cells x (i32 cell id, u32 offset from file start, u32 length), sorted by cell id
  cell payload:
    varint points; each: u8 kind (1 speed camera, 2 bump, 3 fuel) | zz dLat | zz dLng (from the cell's south-west corner)
                         kind 3 only: varint name length | utf-8 name
    varint ways;   each: varint limit km/h | varint nodes | zz dLat, zz dLng (first from the corner, then from the previous)

  cell = 0.05 degrees; id = floor(lat*20) * 1000 + floor(lng*20)

A way is stored in every cell it touches (only the part that touches it, with a ~30 m margin), so one cell is enough to
answer "which limits apply here".

Usage: tr_safety.py <in.osm.pbf> <out.bin> <YYYYMMDD>      prints key=value lines for the workflow
"""
import math
import struct
import sys
from collections import defaultdict

import osmium

CELLS_PER_DEG = 20
E5 = 100_000
CELL_E5 = E5 // CELLS_PER_DEG
MARGIN_E5 = 30            # ~30 m: a road just outside the cell still answers for a rider just inside it
SIMPLIFY_M = 3.0
CAMERA, BUMP, FUEL = 1, 2, 3

# Road classes a motorcycle can be on.
ROADS = {"motorway", "motorway_link", "trunk", "trunk_link", "primary", "primary_link", "secondary", "secondary_link",
         "tertiary", "tertiary_link", "unclassified", "residential", "living_street", "service", "road", "track"}
# traffic_calming values that are not a bump under the wheels.
NOT_A_BUMP = {"island", "painted_island", "choker", "chicane", "no", "none"}
ZONES = {"TR:urban": 50, "TR:rural": 90, "TR:trunk": 110, "TR:motorway": 120}   # national defaults


def parse_limit(v):
    """km/h, 0 = not a usable number.."""
    if not v:
        return 0
    if v in ZONES:
        return ZONES[v]
    digits = ""
    for ch in v:
        if ch not in "0123456789":
            break
        digits += ch
    if not digits:
        return 0
    n = int(digits)
    if "mph" in v:
        n = n * 1609 // 1000
    return n if 5 <= n <= 200 else 0


def varint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def zz(n):
    return varint(n * 2 if n >= 0 else -n * 2 - 1)


def cell_of(lat5, lng5):
    return (lat5 // CELL_E5) * 1000 + lng5 // CELL_E5


def corner(cell):
    return (cell // 1000) * CELL_E5, (cell % 1000) * CELL_E5


def simplify(pts):
    """Douglas-Peucker, [SIMPLIFY_M]; pts = [(lat5, lng5)]."""
    if len(pts) < 3:
        return pts
    ky = 1.1132
    kx = ky * math.cos(math.radians(pts[0][0] / E5))
    keep = [False] * len(pts)
    keep[0] = keep[-1] = True
    stack = [(0, len(pts) - 1)]
    while stack:
        a, b = stack.pop()
        ax, ay = pts[a][1] * kx, pts[a][0] * ky
        dx, dy = pts[b][1] * kx - ax, pts[b][0] * ky - ay
        l2 = dx * dx + dy * dy
        worst, at = 0.0, -1
        for i in range(a + 1, b):
            px, py = pts[i][1] * kx - ax, pts[i][0] * ky - ay
            t = 0.0 if l2 == 0 else max(0.0, min(1.0, (px * dx + py * dy) / l2))
            d = math.hypot(px - t * dx, py - t * dy)
            if d > worst:
                worst, at = d, i
        if worst > SIMPLIFY_M:
            keep[at] = True
            stack += [(a, at), (at, b)]
    return [p for p, k in zip(pts, keep) if k]


def split_by_cell(pts):
    """{cell: [run of points, …]}: for every cell the consecutive segments whose box (+ margin) touches it."""
    runs = defaultdict(list)
    last = {}
    for i in range(len(pts) - 1):
        (la, ga), (lb, gb) = pts[i], pts[i + 1]
        r0, r1 = (min(la, lb) - MARGIN_E5) // CELL_E5, (max(la, lb) + MARGIN_E5) // CELL_E5
        c0, c1 = (min(ga, gb) - MARGIN_E5) // CELL_E5, (max(ga, gb) + MARGIN_E5) // CELL_E5
        for r in range(r0, r1 + 1):
            for c in range(c0, c1 + 1):
                cell = r * 1000 + c
                if last.get(cell) == i - 1 and runs[cell]:
                    runs[cell][-1].append(pts[i + 1])
                else:
                    runs[cell].append([pts[i], pts[i + 1]])
                last[cell] = i
    return runs


class Reader(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.points = defaultdict(set)     # cell -> {(kind, lat5, lng5, name)}
        self.ways = defaultdict(list)      # cell -> [(limit, [pts])]
        self.n = {CAMERA: 0, BUMP: 0, FUEL: 0}
        self.n_ways = 0

    def add(self, kind, lat, lng, name=""):
        lat5, lng5 = round(lat * E5), round(lng * E5)
        s = self.points[cell_of(lat5, lng5)]
        if (kind, lat5, lng5, name) not in s:
            s.add((kind, lat5, lng5, name))
            self.n[kind] += 1

    @staticmethod
    def fuel_name(tags):
        return (tags.get("brand") or tags.get("name") or "").strip()[:40]

    def node(self, n):
        t = n.tags
        if not n.location.valid():
            return
        if t.get("highway") == "speed_camera":
            self.add(CAMERA, n.location.lat, n.location.lon)
        c = t.get("traffic_calming")
        if c and c not in NOT_A_BUMP:
            self.add(BUMP, n.location.lat, n.location.lon)
        if t.get("amenity") == "fuel":
            self.add(FUEL, n.location.lat, n.location.lon, self.fuel_name(t))

    def way(self, w):
        t = w.tags
        fuel = t.get("amenity") == "fuel"
        limit = parse_limit(t.get("maxspeed") or t.get("maxspeed:forward")) if t.get("highway") in ROADS else 0
        if not fuel and not limit:
            return
        pts = [(round(n.location.lat * E5), round(n.location.lon * E5)) for n in w.nodes if n.location.valid()]
        if not pts:
            return
        if fuel:                                        # a station drawn as an area: its middle
            ring = pts[:-1] if len(pts) > 1 and pts[0] == pts[-1] else pts
            self.add(FUEL, sum(p[0] for p in ring) / len(ring) / E5, sum(p[1] for p in ring) / len(ring) / E5, self.fuel_name(t))
        if limit:
            line = [p for i, p in enumerate(pts) if i == 0 or p != pts[i - 1]]
            if len(line) < 2:
                return
            self.n_ways += 1
            for cell, runs in split_by_cell(simplify(line)).items():
                self.ways[cell] += [(limit, r) for r in runs]


def payload(cell, points, ways):
    lat0, lng0 = corner(cell)
    out = bytearray(varint(len(points)))
    for kind, lat5, lng5, name in sorted(points):
        out.append(kind)
        out += zz(lat5 - lat0) + zz(lng5 - lng0)
        if kind == FUEL:
            b = name.encode("utf-8")
            out += varint(len(b)) + b
    out += varint(len(ways))
    for limit, pts in ways:
        out += varint(limit) + varint(len(pts))
        pla, pln = lat0, lng0
        for la, ln in pts:
            out += zz(la - pla) + zz(ln - pln)
            pla, pln = la, ln
    return bytes(out)


def write(path, date, points, ways):
    cells = sorted(set(points) | set(ways))
    blobs = [payload(c, points.get(c, ()), ways.get(c, ())) for c in cells]
    offset = 12 + 12 * len(cells)
    with open(path, "wb") as f:
        f.write(struct.pack(">4sII", b"TRS1", date, len(cells)))
        for c, b in zip(cells, blobs):
            f.write(struct.pack(">iII", c, offset, len(b)))
            offset += len(b)
        for b in blobs:
            f.write(b)
    return len(cells), offset


def main():
    src, dst, date = sys.argv[1], sys.argv[2], int(sys.argv[3])
    r = Reader()
    r.apply_file(src, locations=True)
    n_cells, size = write(dst, date, r.points, r.ways)
    print(f"cameras={r.n[CAMERA]}\nbumps={r.n[BUMP]}\nfuel={r.n[FUEL]}\nways={r.n_ways}\ncells={n_cells}\nbytes={size}")


if __name__ == "__main__":
    main()
