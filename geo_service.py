import json
import math
import time
import urllib.parse
import urllib.request

EARTH_RADIUS_KM = 6371.0
KM_TO_MILES = 0.621371192


def haversine_km(lat1, lon1, lat2, lon2):
    """Distância geodésica (voo de pássaro) em quilômetros."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)
    a = math.sin(d_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
    return EARTH_RADIUS_KM * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def compute_pair_distance(orig, dest, method):
    """Calcula a distância entre dois locais conforme o método escolhido no Console."""
    if orig["id"] == dest["id"]:
        return 0.0

    y1, x1 = float(orig["latitude"]), float(orig["longitude"])
    y2, x2 = float(dest["latitude"]), float(dest["longitude"])

    if method == "Euclidian distances":
        return round(math.hypot(x2 - x1, y2 - y1), 3)
    if method == "Rounded Euclidian distances":
        return float(round(math.hypot(x2 - x1, y2 - y1)))
    if method == "Rectilinear (Manhattan) distances":
        return round(abs(x2 - x1) + abs(y2 - y1), 3)
    if method == "Bird flight distances (miles)":
        return round(haversine_km(y1, x1, y2, x2) * KM_TO_MILES, 3)

    # Padrão: Bird flight distances (km)
    return round(haversine_km(y1, x1, y2, x2), 3)


def fetch_osrm_table(locations, travel_mode="Driving"):
    """Consulta a API pública OSRM (OpenStreetMap) para obter matrizes reais de distância (m) e duração (s)."""
    profile = "foot" if travel_mode == "Walking" else "driving"
    coords = ";".join(f"{float(loc['longitude']):.6f},{float(loc['latitude']):.6f}" for loc in locations)
    url = f"https://router.project-osrm.org/table/v1/{profile}/{coords}?annotations=distance,duration"
    req = urllib.request.Request(url, headers={"User-Agent": "VRP-Web-Solver/3.8"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    if payload.get("code") != "Ok":
        raise RuntimeError(payload.get("message", "Falha na API OSRM"))
    return payload.get("distances"), payload.get("durations")


def populate_distance_matrix(locations, settings, existing_map=None):
    """
    Calcula todas as distâncias e durações entre os locais.
    Retorna lista de tuplas (origin_id, dest_id, distance, duration) e lista de avisos.
    """
    dist_method = settings.get("distance_method", "Bird flight distances (km)")
    dur_method = settings.get("duration_method", "Average vehicle speed")
    travel_mode = settings.get("travel_mode", "Driving")
    avg_speed = max(float(settings.get("avg_speed", 60) or 60), 0.001)
    existing_map = existing_map or {}
    warnings = []

    use_osrm = (
        dist_method in ("OSRM driving distances (km)", "OSRM driving distances (miles)")
        or dur_method == "OSRM driving durations"
    )

    osrm_dists = None
    osrm_durs = None
    if use_osrm and len(locations) >= 2:
        try:
            osrm_dists, osrm_durs = fetch_osrm_table(locations, travel_mode=travel_mode)
        except Exception as exc:
            warnings.append(
                f"API OSRM indisponível ({exc}). Aplicado fallback para distância geodésica (Haversine) e velocidade média."
            )

    rows = []
    for i, orig in enumerate(locations):
        for j, dest in enumerate(locations):
            oid, did = orig["id"], dest["id"]
            if oid == did:
                rows.append((oid, did, 0.0, 0.0))
                continue

            prev = existing_map.get((oid, did))

            # Distância
            if dist_method == "Manual entry" and prev is not None:
                dist = float(prev["distance"])
            elif dist_method in ("OSRM driving distances (km)", "OSRM driving distances (miles)") and osrm_dists:
                raw_m = osrm_dists[i][j]
                if raw_m is None:
                    dist_km = haversine_km(orig["latitude"], orig["longitude"], dest["latitude"], dest["longitude"])
                    warnings.append(f"Sem rota viária entre {orig['name']} e {dest['name']}; usado fallback Haversine.")
                else:
                    dist_km = raw_m / 1000.0
                dist = round(dist_km * KM_TO_MILES, 3) if "miles" in dist_method else round(dist_km, 3)
            else:
                fallback_method = (
                    "Bird flight distances (miles)"
                    if dist_method == "OSRM driving distances (miles)"
                    else ("Bird flight distances (km)" if dist_method == "OSRM driving distances (km)" else dist_method)
                )
                dist = compute_pair_distance(orig, dest, fallback_method)

            # Duração (em minutos)
            if dur_method == "Manual entry" and prev is not None:
                dur = float(prev["duration"])
            elif dur_method == "OSRM driving durations" and osrm_durs and osrm_durs[i][j] is not None:
                dur = round(osrm_durs[i][j] / 60.0, 2)
                if travel_mode == "Truck":
                    dur = round(dur * 1.15, 2)
            else:
                # Velocidade média (unidades de distância por hora -> minutos)
                dur = round((dist / avg_speed) * 60.0, 2)

            rows.append((oid, did, dist, dur))

    return rows, warnings


def geocode_address(address):
    """Geocodifica um endereço textual usando Nominatim (OpenStreetMap) sem necessidade de chave paga."""
    if not address or not address.strip():
        return None
    query = urllib.parse.urlencode({"q": address.strip(), "format": "json", "limit": 1})
    url = f"https://nominatim.openstreetmap.org/search?{query}"
    req = urllib.request.Request(url, headers={"User-Agent": "VRP-Web-Solver/3.8 (local-app)"})
    with urllib.request.urlopen(req, timeout=12) as resp:
        results = json.loads(resp.read().decode("utf-8"))
    if not results:
        return None
    return float(results[0]["lat"]), float(results[0]["lon"])


def batch_geocode_locations(locations):
    """Geocodifica em lote todos os locais com endereço preenchido respeitando o rate limit do Nominatim."""
    updated = []
    errors = []
    for loc in locations:
        addr = (loc.get("address") or "").strip()
        if not addr:
            continue
        try:
            coords = geocode_address(addr)
            if coords:
                updated.append((loc["id"], round(coords[0], 6), round(coords[1], 6)))
            else:
                errors.append(f"{loc['name']}: endereço não encontrado ({addr}).")
        except Exception as exc:
            errors.append(f"{loc['name']}: erro de conexão ({exc}).")
        time.sleep(1.0)  # Política de uso do Nominatim: máx 1 req/s
    return updated, errors
