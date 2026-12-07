#!/usr/bin/env python3
"""
Fast Taiwan Solar Crawler using concurrent requests + adaptive grid refinement.

Optimizations over crawl.php:
1. No pre-request needed (GetOnePointByQuery is unnecessary)
2. Concurrent requests via ThreadPoolExecutor (default 5 workers)
3. Adaptive subdivision: when a cell hits the ~50-result API cap,
   automatically subdivides into 4 smaller cells to capture all points
4. Update mode: only re-fetches cells that previously had data
5. No external dependencies — stdlib only
"""

import argparse
import csv
import json
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

API_URL = "https://public.revo.org.tw/GraphicAPI/api/Point"
HEADERS = {
    "Accept": "application/json",
    "Content-Type": "application/json",
    "Origin": "https://public.revo.org.tw",
    "Referer": "https://public.revo.org.tw/GraphicWeb",
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
}

TAIWAN_BOUNDS = {
    "mainland": {"minLat": 21.9, "maxLat": 25.3, "minLng": 119.5, "maxLng": 121.9},
    "penghu": {"minLat": 23.2, "maxLat": 23.8, "minLng": 119.2, "maxLng": 119.9},
    "kinmen": {"minLat": 24.2, "maxLat": 24.6, "minLng": 118.1, "maxLng": 118.6},
    "matsu": {"minLat": 25.9, "maxLat": 26.4, "minLng": 119.8, "maxLng": 120.5},
}

RESULT_CAP = 45
MIN_STEP = 0.01
BASE_STEP = 0.1

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_FILE = BASE_DIR / "data" / "raw" / "taiwan_solar_all.json"
GEOJSON_FILE = BASE_DIR / "data" / "geojson" / "taiwan_solar_all.geojson"
CSV_FILE = BASE_DIR / "data" / "processed" / "taiwan_solar_all.csv"
LOG_FILE = BASE_DIR / "logs" / "crawler.log"

_log_lock = threading.Lock()
_ids_lock = threading.Lock()


def log(msg):
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    with _log_lock:
        print(line, flush=True)
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, "a") as f:
            f.write(line + "\n")


def generate_grid(step=BASE_STEP):
    coords = []
    for region, b in TAIWAN_BOUNDS.items():
        lat = b["minLat"]
        while lat <= b["maxLat"]:
            lng = b["minLng"]
            while lng <= b["maxLng"]:
                coords.append({"lat": round(lat, 4), "lng": round(lng, 4), "step": step, "region": region})
                lng += step
            lat += step
    return coords


def load_existing_data():
    if DATA_FILE.exists():
        data = json.loads(DATA_FILE.read_text())
        if data and "points" in data:
            return data["points"]
    return []


def get_populated_grid_keys(points, step=BASE_STEP):
    keys = set()
    for p in points:
        lat = round(float(p["y"]) // step * step, 4)
        lng = round(float(p["x"]) // step * step, 4)
        keys.add(f"{lat},{lng}")
    return keys


def fetch_points(lng, lat, radius):
    payload = json.dumps({"Mode": 3, "X": str(lng), "Y": str(lat), "Radius": str(radius)}).encode()
    req = urllib.request.Request(API_URL, data=payload, headers=HEADERS, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status != 200:
                return None
            data = json.loads(resp.read())
            return data if isinstance(data, list) else None
    except Exception as e:
        log(f"  Error at ({lat},{lng}): {e}")
        return None


def fetch_cell(cell, all_point_ids, depth=0):
    lat, lng, step = cell["lat"], cell["lng"], cell["step"]
    radius = int(step * 111000 * 0.75)
    center_lat = lat + step / 2
    center_lng = lng + step / 2

    points = fetch_points(center_lng, center_lat, radius)
    if points is None:
        return []

    with _ids_lock:
        new_points = [p for p in points if p.get("pointId") and p["pointId"] not in all_point_ids]
        for p in new_points:
            all_point_ids.add(p["pointId"])

    if len(points) >= RESULT_CAP and step > MIN_STEP:
        half = step / 2
        subcells = [
            {"lat": lat, "lng": lng, "step": half, "region": cell["region"]},
            {"lat": lat, "lng": lng + half, "step": half, "region": cell["region"]},
            {"lat": lat + half, "lng": lng, "step": half, "region": cell["region"]},
            {"lat": lat + half, "lng": lng + half, "step": half, "region": cell["region"]},
        ]
        prefix = "  " * (depth + 1)
        log(f"{prefix}Cell ({lat:.3f},{lng:.3f}) hit cap ({len(points)}) — subdividing (step={half:.4f})")
        sub_results = []
        for sc in subcells:
            sub_results.extend(fetch_cell(sc, all_point_ids, depth + 1))
        return new_points + sub_results

    return new_points


def crawl(update_mode=False, concurrency=5, delay=0.2):
    log("Starting fast crawl")
    existing = load_existing_data()
    all_point_ids = {p["pointId"] for p in existing if p.get("pointId")}
    log(f"Loaded {len(existing)} existing points ({len(all_point_ids)} unique IDs)")

    grid = generate_grid()
    total_grid = len(grid)

    if update_mode:
        populated = get_populated_grid_keys(existing)
        grid = [c for c in grid if f"{c['lat']},{c['lng']}" in populated]
        log(f"Update mode: {len(grid)} populated cells out of {total_grid}")
    else:
        log(f"Full crawl: {total_grid} grid cells")

    all_new_points = []
    completed = 0

    with ThreadPoolExecutor(max_workers=concurrency) as executor:
        futures = {executor.submit(fetch_cell, cell, all_point_ids): cell for cell in grid}
        for future in as_completed(futures):
            completed += 1
            try:
                pts = future.result()
            except Exception as e:
                log(f"  Cell error: {e}")
                pts = []
            if pts:
                all_new_points.extend(pts)
            if completed % 20 == 0 or completed == len(grid):
                log(f"Progress: {completed}/{len(grid)} cells, total new: {len(all_new_points)}")
            if completed % 100 == 0:
                save_data(deduplicate(existing + all_new_points))

    all_points = deduplicate(existing + all_new_points)
    save_data(all_points)
    export_csv(all_points)
    export_geojson(all_points)
    log(f"Done. Total: {len(all_points)} points ({len(all_new_points)} new this run)")
    show_summary(all_points)


def deduplicate(points):
    seen = set()
    unique = []
    for p in points:
        pid = p.get("pointId")
        if pid and pid not in seen:
            seen.add(pid)
            unique.append(p)
    return unique


def save_data(points):
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "total_points": len(points),
        "grid_bounds": TAIWAN_BOUNDS,
        "points": points,
    }
    DATA_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2))


def export_csv(points):
    CSV_FILE.parent.mkdir(parents=True, exist_ok=True)
    headers = [
        "pointId", "id", "name", "countryId", "townId", "address",
        "longitude", "latitude", "categoryId", "seq",
        "installer_name", "status", "renewable_type", "equipment_type",
        "location_type", "capacity_kw",
    ]
    with open(CSV_FILE, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(headers)
        for p in points:
            info = extract_installer_info(p)
            w.writerow([
                p.get("pointId", ""), p.get("id", ""), p.get("name", ""),
                p.get("countryId", ""), p.get("townId", ""), p.get("address", ""),
                p.get("x", ""), p.get("y", ""), p.get("categoryId", ""),
                p.get("seq", ""),
                info.get("installer_name", ""), info.get("status", ""),
                info.get("renewable_type", ""), info.get("equipment_type", ""),
                info.get("location_type", ""), info.get("capacity", ""),
            ])
    log(f"Exported CSV: {CSV_FILE}")


def export_geojson(points):
    GEOJSON_FILE.parent.mkdir(parents=True, exist_ok=True)
    features = []
    for p in points:
        try:
            lng, lat = float(p["x"]), float(p["y"])
        except (KeyError, ValueError, TypeError):
            continue
        info = extract_installer_info(p)
        features.append({
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [lng, lat]},
            "properties": {
                "pointId": p.get("pointId"),
                "name": p.get("name"),
                "address": p.get("address"),
                "countryId": p.get("countryId"),
                "townId": p.get("townId"),
                "installer_name": info.get("installer_name"),
                "status": info.get("status"),
                "capacity_kw": info.get("capacity"),
                "renewable_type": info.get("renewable_type"),
                "equipment_type": info.get("equipment_type"),
                "location_type": info.get("location_type"),
            },
        })
    geojson = {"type": "FeatureCollection", "features": features}
    GEOJSON_FILE.write_text(json.dumps(geojson, ensure_ascii=False))
    log(f"Exported GeoJSON: {GEOJSON_FILE} ({len(features)} features)")


def extract_installer_info(point):
    info = {}
    for group in point.get("groupContent") or []:
        val = group.get("value")
        if val:
            try:
                d = json.loads(val)
            except (json.JSONDecodeError, TypeError):
                continue
            info["installer_name"] = d.get("設置者名稱", "")
            info["status"] = d.get("案件狀態", "")
            info["renewable_type"] = d.get("再生能源類別", "")
            info["equipment_type"] = d.get("設備型別", "")
            info["location_type"] = d.get("設置位置", "")
            info["capacity"] = d.get("商轉容量", "")
            break
    return info


def show_summary(points):
    total_cap = 0
    status_counts = {}
    location_counts = {}
    for p in points:
        info = extract_installer_info(p)
        s = info.get("status") or "Unknown"
        status_counts[s] = status_counts.get(s, 0) + 1
        loc = info.get("location_type") or "Unknown"
        location_counts[loc] = location_counts.get(loc, 0) + 1
        try:
            total_cap += float(info.get("capacity", ""))
        except (ValueError, TypeError):
            pass

    log("\n=== TAIWAN SOLAR SUMMARY ===")
    log(f"Total installations: {len(points)}")
    log(f"Total capacity: {total_cap:,.2f} kW")
    log("\nBy Status:")
    for s, c in sorted(status_counts.items(), key=lambda x: -x[1]):
        log(f"  {s}: {c}")
    log("\nBy Location Type:")
    for loc, c in sorted(location_counts.items(), key=lambda x: -x[1]):
        log(f"  {loc}: {c}")
    log("=" * 28)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Fast Taiwan Solar Crawler")
    parser.add_argument("-u", "--update", action="store_true", help="Only refetch cells with existing data")
    parser.add_argument("-c", "--concurrency", type=int, default=5, help="Max concurrent requests (default: 5)")
    parser.add_argument("-d", "--delay", type=float, default=0.2, help="Delay between batches in seconds (default: 0.2)")
    args = parser.parse_args()

    log(f"Config: update={args.update}, concurrency={args.concurrency}, delay={args.delay}s")
    crawl(update_mode=args.update, concurrency=args.concurrency, delay=args.delay)
