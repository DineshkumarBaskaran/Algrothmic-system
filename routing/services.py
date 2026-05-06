import csv
import hashlib
import json
import math
from dataclasses import dataclass
from typing import Any

import requests
from django.conf import settings
from django.core.cache import cache


CSV_PATH = settings.BASE_DIR / "fuel-prices-for-be-assessment.csv"
GEOCODE_CACHE_PATH = settings.BASE_DIR / "station_geocode_cache.json"
OSRM_BASE_URL = "https://router.project-osrm.org/route/v1/driving"
CENSUS_GEOCODE_URL = "https://geocoding.geo.census.gov/geocoder/locations/onelineaddress"
ARCGIS_GEOCODE_URL = "https://geocode.arcgis.com/arcgis/rest/services/World/GeocodeServer/findAddressCandidates"
NOMINATIM_GEOCODE_URL = "https://nominatim.openstreetmap.org/search"

MAX_RANGE_MILES = 500
MPG = 10
TANK_GALLONS = MAX_RANGE_MILES / MPG
MAX_OFF_ROUTE_MILES = 35
MAX_FULL_GEOCODE_PER_REQUEST = 40
MAX_CITY_GEOCODE_PER_REQUEST = 25
ROUTE_STATE_SAMPLE_COUNT = 36


# Approximate centroids for US states (rough geographic filter for CSV rows).
STATE_CENTROIDS: dict[str, tuple[float, float]] = {
    "AL": (32.806671, -86.791130),
    "AR": (34.969704, -92.373123),
    "AZ": (33.729759, -111.431221),
    "CA": (36.116203, -119.681564),
    "CO": (39.059811, -105.311104),
    "CT": (41.597782, -72.755371),
    "DC": (38.897438, -77.026817),
    "DE": (39.318523, -75.507141),
    "FL": (27.766279, -81.686783),
    "GA": (33.040619, -83.643074),
    "IA": (42.011539, -93.210526),
    "ID": (44.240459, -114.478828),
    "IL": (40.349457, -88.986137),
    "IN": (39.849426, -86.258278),
    "KS": (38.526600, -96.726486),
    "KY": (37.668140, -84.670067),
    "LA": (31.169546, -91.867805),
    "MA": (42.230171, -71.530106),
    "MD": (39.063946, -76.802101),
    "ME": (45.253783, -69.445468),
    "MI": (43.326618, -84.536095),
    "MN": (45.694454, -93.900192),
    "MO": (38.456085, -92.288368),
    "MS": (32.741646, -89.678696),
    "MT": (46.921925, -110.454353),
    "NC": (35.630066, -79.806419),
    "ND": (47.528912, -99.784012),
    "NE": (41.125370, -98.268082),
    "NH": (43.452492, -71.563896),
    "NJ": (40.298904, -74.521011),
    "NM": (34.840515, -106.248482),
    "NV": (38.313515, -117.055374),
    "NY": (42.165726, -74.948051),
    "OH": (40.388783, -82.764915),
    "OK": (35.565342, -96.928917),
    "OR": (44.572021, -122.070938),
    "PA": (40.590752, -77.209755),
    "RI": (41.680893, -71.511780),
    "SC": (33.856892, -80.945007),
    "SD": (44.299782, -99.438828),
    "TN": (35.747845, -86.692345),
    "TX": (31.054487, -97.563461),
    "UT": (40.150032, -111.862434),
    "VA": (37.769337, -78.169968),
    "VT": (44.045876, -72.710686),
    "WA": (47.400902, -121.490494),
    "WI": (44.268543, -89.616508),
    "WV": (38.468010, -80.969666),
    "WY": (42.755966, -107.302490),
}


@dataclass
class Station:
    name: str
    address: str
    city: str
    state: str
    price: float
    lat: float | None = None
    lon: float | None = None

    @property
    def full_address(self) -> str:
        return f"{self.address}, {self.city}, {self.state}, USA"


@dataclass
class SnappedStation:
    station: Station
    route_mile: float
    off_route_miles: float


def _haversine_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 3958.8
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2) ** 2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return r * c


def _decode_polyline(polyline_str: str, precision: int = 5) -> list[tuple[float, float]]:
    index, lat, lng = 0, 0, 0
    coordinates: list[tuple[float, float]] = []
    factor = 10**precision

    while index < len(polyline_str):
        for coord in ("lat", "lng"):
            shift, result = 0, 0
            while True:
                byte = ord(polyline_str[index]) - 63
                index += 1
                result |= (byte & 0x1F) << shift
                shift += 5
                if byte < 0x20:
                    break
            delta = ~(result >> 1) if result & 1 else (result >> 1)
            if coord == "lat":
                lat += delta
            else:
                lng += delta
        coordinates.append((lat / factor, lng / factor))
    return coordinates


def _cumulative_miles(points: list[tuple[float, float]]) -> list[float]:
    cum = [0.0]
    for idx in range(1, len(points)):
        seg = _haversine_miles(points[idx - 1][0], points[idx - 1][1], points[idx][0], points[idx][1])
        cum.append(cum[-1] + seg)
    return cum


def _segment_closest_point_miles(
    lat: float, lon: float, lat1: float, lon1: float, lat2: float, lon2: float
) -> tuple[float, float, float, float]:
    dy = lat2 - lat1
    dx = lon2 - lon1
    if dx * dx + dy * dy < 1e-18:
        d = _haversine_miles(lat, lon, lat1, lon1)
        return 0.0, d, lat1, lon1
    t = ((lat - lat1) * dy + (lon - lon1) * dx) / (dx * dx + dy * dy)
    t = max(0.0, min(1.0, t))
    clat = lat1 + t * dy
    clon = lon1 + t * dx
    d = _haversine_miles(lat, lon, clat, clon)
    return t, d, clat, clon


def _snap_to_route(
    lat: float, lon: float, points: list[tuple[float, float]], cum: list[float]
) -> tuple[float, float, float, float]:
    best_off = float("inf")
    best_route_mile = 0.0
    best_clat = points[0][0]
    best_clon = points[0][1]
    for idx in range(1, len(points)):
        lat1, lon1 = points[idx - 1]
        lat2, lon2 = points[idx]
        seg_len = cum[idx] - cum[idx - 1]
        if seg_len < 1e-9:
            continue
        t, off, clat, clon = _segment_closest_point_miles(lat, lon, lat1, lon1, lat2, lon2)
        route_mile = cum[idx - 1] + t * seg_len
        if off < best_off:
            best_off = off
            best_route_mile = route_mile
            best_clat = clat
            best_clon = clon
    return best_route_mile, best_off, best_clat, best_clon


def _min_distance_to_polyline_miles(
    lat: float, lon: float, points: list[tuple[float, float]], cum: list[float]
) -> float:
    _, off, _, _ = _snap_to_route(lat, lon, points, cum)
    return off


def _states_near_route(points: list[tuple[float, float]], cum: list[float], total_miles: float) -> set[str]:
    if total_miles <= 0:
        return set(STATE_CENTROIDS.keys())
    found: set[str] = set()
    n = ROUTE_STATE_SAMPLE_COUNT
    for i in range(n):
        target = total_miles * (i + 0.5) / n
        lat, lon = points[0]
        d = 0.0
        for idx in range(1, len(points)):
            seg = cum[idx] - cum[idx - 1]
            if d + seg >= target:
                ratio = (target - d) / max(seg, 1e-9)
                lat = points[idx - 1][0] + (points[idx][0] - points[idx - 1][0]) * ratio
                lon = points[idx - 1][1] + (points[idx][1] - points[idx - 1][1]) * ratio
                break
            d += seg
        best_st: str | None = None
        best_d = float("inf")
        for st, (slat, slon) in STATE_CENTROIDS.items():
            dd = _haversine_miles(lat, lon, slat, slon)
            if dd < best_d:
                best_d = dd
                best_st = st
        if best_st is not None and best_d < 450:
            found.add(best_st)
    if not found:
        return set(STATE_CENTROIDS.keys())
    return found


def _load_station_geocode_cache() -> dict[str, dict[str, float]]:
    if not GEOCODE_CACHE_PATH.exists():
        return {}
    try:
        return json.loads(GEOCODE_CACHE_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def _save_station_geocode_cache(geocode_cache: dict[str, dict[str, float]]) -> None:
    GEOCODE_CACHE_PATH.write_text(json.dumps(geocode_cache), encoding="utf-8")


def load_station_prices() -> list[Station]:
    cache_key = "station_prices_v2"
    stations = cache.get(cache_key)
    if stations is not None:
        return stations

    if not CSV_PATH.exists():
        raise FileNotFoundError(f"Missing fuel price file: {CSV_PATH}")

    grouped: dict[str, Station] = {}
    with CSV_PATH.open(mode="r", encoding="utf-8-sig", newline="") as csv_file:
        reader = csv.DictReader(csv_file)
        for row in reader:
            name = (row.get("Truckstop Name") or "").strip()
            address = (row.get("Address") or "").strip()
            city = (row.get("City") or "").strip()
            state = (row.get("State") or "").strip()
            if not (name and city and state):
                continue
            try:
                price = float((row.get("Retail Price") or "").strip())
            except ValueError:
                continue

            key = f"{name}|{address}|{city}|{state}"
            existing = grouped.get(key)
            if existing is None or price < existing.price:
                grouped[key] = Station(name=name, address=address, city=city, state=state, price=price)

    stations = list(grouped.values())
    cache.set(cache_key, stations, timeout=60 * 60)
    return stations


def geocode_address(address: str) -> tuple[float, float]:
    response = requests.get(
        CENSUS_GEOCODE_URL,
        params={"address": address, "benchmark": "Public_AR_Current", "format": "json"},
        timeout=15,
    )
    response.raise_for_status()
    data = response.json()
    matches = data.get("result", {}).get("addressMatches", [])
    if matches:
        coords = matches[0]["coordinates"]
        return coords["y"], coords["x"]

    arcgis = requests.get(
        ARCGIS_GEOCODE_URL,
        params={"f": "pjson", "singleLine": address, "maxLocations": 1},
        timeout=15,
    )
    arcgis.raise_for_status()
    arcgis_data = arcgis.json()
    candidates = arcgis_data.get("candidates", [])
    if candidates:
        location = candidates[0].get("location", {})
        lat = location.get("y")
        lon = location.get("x")
        if lat is not None and lon is not None:
            return float(lat), float(lon)

    fallback = requests.get(
        NOMINATIM_GEOCODE_URL,
        params={"q": address, "format": "json", "limit": 1, "countrycodes": "us"},
        headers={"User-Agent": "algorithmic-systems-django-assessment"},
        timeout=15,
    )
    fallback.raise_for_status()
    fallback_data = fallback.json()
    if not fallback_data:
        raise ValueError(f"Unable to geocode address: {address}")
    first = fallback_data[0]
    return float(first["lat"]), float(first["lon"])


def get_route(start_lat: float, start_lon: float, end_lat: float, end_lon: float) -> dict[str, Any]:
    route_cache_key = f"route_{start_lat:.5f}_{start_lon:.5f}_{end_lat:.5f}_{end_lon:.5f}"
    cached = cache.get(route_cache_key)
    if cached is not None:
        return cached

    url = f"{OSRM_BASE_URL}/{start_lon},{start_lat};{end_lon},{end_lat}"
    response = requests.get(url, params={"overview": "full", "geometries": "polyline"}, timeout=20)
    response.raise_for_status()
    data = response.json()
    routes = data.get("routes", [])
    if not routes:
        raise ValueError("No route found for provided locations")

    route = routes[0]
    polyline = route["geometry"]
    points = _decode_polyline(polyline)
    distance_miles = route["distance"] / 1609.344
    duration_seconds = route["duration"]

    payload = {
        "polyline": polyline,
        "points": points,
        "distance_miles": distance_miles,
        "duration_seconds": duration_seconds,
    }
    cache.set(route_cache_key, payload, timeout=60 * 60)
    return payload


def _ensure_station_geocoded(station: Station, geocode_cache: dict[str, dict[str, float]]) -> bool:
    key = station.full_address
    if key in geocode_cache:
        station.lat = geocode_cache[key]["lat"]
        station.lon = geocode_cache[key]["lon"]
        return True
    try:
        lat, lon = geocode_address(station.full_address)
    except Exception:
        return False
    station.lat = lat
    station.lon = lon
    geocode_cache[key] = {"lat": lat, "lon": lon}
    return True


def _ensure_city_center(
    city: str,
    state: str,
    city_cache: dict[str, dict[str, float] | None],
    geocode_cache: dict[str, dict[str, float]],
    city_lookups: int,
) -> tuple[tuple[float, float] | None, int]:
    ck = f"__city__|{city}|{state}"
    if ck in geocode_cache:
        return (geocode_cache[ck]["lat"], geocode_cache[ck]["lon"]), city_lookups
    if ck in city_cache:
        v = city_cache[ck]
        return (None if v is None else (v["lat"], v["lon"])), city_lookups
    if city_lookups >= MAX_CITY_GEOCODE_PER_REQUEST:
        return None, city_lookups
    try:
        lat, lon = geocode_address(f"{city}, {state}, USA")
    except Exception:
        city_cache[ck] = None
        return None, city_lookups + 1
    city_cache[ck] = {"lat": lat, "lon": lon}
    geocode_cache[ck] = {"lat": lat, "lon": lon}
    return (lat, lon), city_lookups + 1


def _collect_snapped_corridor_stations(
    stations: list[Station],
    points: list[tuple[float, float]],
    cum: list[float],
    allowed_states: set[str],
    geocode_cache: dict[str, dict[str, float]],
) -> tuple[list[SnappedStation], dict[str, dict[str, float] | None], int, int]:
    city_memo: dict[str, dict[str, float] | None] = {}
    city_lookups = 0
    full_geocodes = 0
    filtered = [s for s in stations if s.state in allowed_states]
    filtered.sort(key=lambda s: s.price)

    snapped: list[SnappedStation] = []
    seen_addr: set[str] = set()

    for station in filtered:
        cc, city_lookups = _ensure_city_center(station.city, station.state, city_memo, geocode_cache, city_lookups)
        if cc is None:
            continue
        clat, clon = cc
        if _min_distance_to_polyline_miles(clat, clon, points, cum) > 95:
            continue

        was_cached = station.full_address in geocode_cache
        if not was_cached and full_geocodes >= MAX_FULL_GEOCODE_PER_REQUEST:
            continue
        if not _ensure_station_geocoded(station, geocode_cache):
            continue
        if not was_cached:
            full_geocodes += 1

        assert station.lat is not None and station.lon is not None
        route_mile, off_route, _, _ = _snap_to_route(station.lat, station.lon, points, cum)
        if off_route > MAX_OFF_ROUTE_MILES:
            continue
        if station.full_address in seen_addr:
            continue
        seen_addr.add(station.full_address)
        snapped.append(SnappedStation(station=station, route_mile=route_mile, off_route_miles=off_route))

    snapped.sort(key=lambda x: x.route_mile)
    return snapped, city_memo, city_lookups, full_geocodes


def _min_price_corridor(snapped: list[SnappedStation]) -> float | None:
    if not snapped:
        return None
    return min(s.station.price for s in snapped)


def _simulate_refueling(
    total_distance: float, snapped: list[SnappedStation]
) -> tuple[list[dict[str, Any]], float]:
    mile = 0.0
    fuel_gal = TANK_GALLONS
    total_cost = 0.0
    fuel_stops: list[dict[str, Any]] = []
    stop_no = 0
    used_addr: set[str] = set()

    while mile < total_distance - 1e-6:
        reach_mile = mile + fuel_gal * MPG
        if reach_mile >= total_distance - 1e-6:
            break

        candidates = []
        for s in snapped:
            if s.station.full_address in used_addr:
                continue
            if s.route_mile <= mile + 1e-6:
                continue
            if s.route_mile <= reach_mile + 1e-6:
                candidates.append(s)

        if not candidates:
            raise ValueError(
                "No fuel station found within range along the route corridor. "
                "Try again after more stations are geocoded, or expand coverage."
            )

        best = min(candidates, key=lambda x: (x.station.price, -x.route_mile))
        leg = best.route_mile - mile
        fuel_gal -= leg / MPG
        if fuel_gal < -1e-4:
            raise ValueError("Fuel simulation inconsistency: tank would run empty before selected stop.")

        buy_gal = TANK_GALLONS - fuel_gal
        total_cost += buy_gal * best.station.price
        fuel_gal = TANK_GALLONS
        mile = best.route_mile
        used_addr.add(best.station.full_address)
        stop_no += 1

        fuel_stops.append(
            {
                "stop_number": stop_no,
                "name": best.station.name,
                "address": best.station.address,
                "city": best.station.city,
                "state": best.station.state,
                "price_per_gallon": round(best.station.price, 3),
                "lat": best.station.lat,
                "lon": best.station.lon,
                "route_mile": round(best.route_mile, 2),
                "off_route_miles": round(best.off_route_miles, 2),
                "gallons_purchased": round(buy_gal, 2),
            }
        )

    return fuel_stops, total_cost


def compute_fuel_plan(start: str, finish: str) -> dict[str, Any]:
    key_src = f"{start.strip().lower()}|{finish.strip().lower()}"
    result_key = "fp:" + hashlib.sha256(key_src.encode("utf-8")).hexdigest()
    cached_result = cache.get(result_key)
    if cached_result is not None:
        return cached_result

    start_lat, start_lon = geocode_address(f"{start}, USA")
    end_lat, end_lon = geocode_address(f"{finish}, USA")
    route = get_route(start_lat, start_lon, end_lat, end_lon)
    points = route["points"]
    total_distance = route["distance_miles"]
    cum = _cumulative_miles(points)

    stations = load_station_prices()
    geocode_cache = _load_station_geocode_cache()

    allowed_states = _states_near_route(points, cum, total_distance)
    snapped, _city_memo, _cl, _fg = _collect_snapped_corridor_stations(
        stations, points, cum, allowed_states, geocode_cache
    )
    _save_station_geocode_cache(geocode_cache)

    min_px = _min_price_corridor(snapped)
    baseline_price = min_px if min_px is not None else 3.5

    gallons_trip = total_distance / MPG

    if total_distance <= MAX_RANGE_MILES:
        result = {
            "start": {"query": start, "lat": start_lat, "lon": start_lon},
            "finish": {"query": finish, "lat": end_lat, "lon": end_lon},
            "distance_miles": round(total_distance, 2),
            "duration_hours": round(route["duration_seconds"] / 3600, 2),
            "route_polyline": route["polyline"],
            "fuel_stops": [],
            "estimated_total_fuel_cost": round(gallons_trip * baseline_price, 2),
            "assumptions": {
                "vehicle_mpg": MPG,
                "max_range_miles": MAX_RANGE_MILES,
                "tank_gallons": TANK_GALLONS,
                "corridor_max_off_route_miles": MAX_OFF_ROUTE_MILES,
                "no_stop_trip_pricing": f"Uses minimum CSV retail among stations within {MAX_OFF_ROUTE_MILES} mi of route (fallback {baseline_price}).",
                "route_calls": "1 OSRM route request per origin-destination pair (cached).",
            },
        }
        cache.set(result_key, result, timeout=60 * 60)
        return result

    fuel_stops, purchase_cost = _simulate_refueling(total_distance, snapped)

    result = {
        "start": {"query": start, "lat": start_lat, "lon": start_lon},
        "finish": {"query": finish, "lat": end_lat, "lon": end_lon},
        "distance_miles": round(total_distance, 2),
        "duration_hours": round(route["duration_seconds"] / 3600, 2),
        "route_polyline": route["polyline"],
        "fuel_stops": fuel_stops,
        "estimated_total_fuel_cost": round(purchase_cost, 2),
        "assumptions": {
            "vehicle_mpg": MPG,
            "max_range_miles": MAX_RANGE_MILES,
            "tank_gallons": TANK_GALLONS,
            "corridor_max_off_route_miles": MAX_OFF_ROUTE_MILES,
            "refuel_policy": "Start with a full tank; buy only enough to refill to full at each stop; choose cheapest reachable station along the route ahead of you.",
            "route_calls": "1 OSRM route request per origin-destination pair (cached).",
        },
    }
    cache.set(result_key, result, timeout=60 * 60)
    return result
