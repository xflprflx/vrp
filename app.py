import csv
import io
import json
from flask import Flask, Response, jsonify, render_template, request
from database import (
    get_connection,
    get_latest_solution,
    get_settings,
    init_db,
    reset_db,
    sync_compatibility,
    update_settings,
)
from external_solver import run_external_solver
from feasibility import OBJECTIVE_META, check_full_solution
from geo_service import batch_geocode_locations, populate_distance_matrix
from i18n import TRANSLATIONS
from operations import apply_fleet
from ops_api import bp as ops_bp
from solver import solve_vrp_lns

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024  # uploads de planilhas até 20 MB
# Interface web local e API de integração (token opcional via VRP_API_TOKEN) compartilham as mesmas rotas
app.register_blueprint(ops_bp, url_prefix="/api/ops", name="api_ops")
app.register_blueprint(ops_bp, url_prefix="/api/v1", name="api_v1")

SOLVER_STATE = {
    "running": False,
    "iterations": 0,
    "percent": 0,
    "best_display": "-",
    "objective_label": "",
    "message": "Pronto",
}


def load_full_problem(conn, effective_fleet=True):
    """
    Carrega todos os dados do problema a partir do SQLite.
    effective_fleet=True substitui a quantidade de veículos pelas placas cadastradas/disponíveis no turno
    de planejamento (usado pelo solver e pela verificação de viabilidade).
    """
    settings = get_settings(conn)
    locations = [dict(r) for r in conn.execute("SELECT * FROM locations ORDER BY is_depot DESC, id ASC").fetchall()]
    distances = [dict(r) for r in conn.execute("SELECT * FROM distances").fetchall()]
    vehicle_types = [dict(r) for r in conn.execute("SELECT * FROM vehicle_types ORDER BY id ASC").fetchall()]
    if effective_fleet:
        vehicle_types = apply_fleet(conn, vehicle_types, settings)
    compatibility = [dict(r) for r in conn.execute("SELECT * FROM vehicle_compatibility").fetchall()]
    return settings, locations, distances, vehicle_types, compatibility


@app.route("/")
def index():
    """Renderiza a interface SPA completa."""
    return render_template("index.html")


@app.route("/api/bootstrap", methods=["GET"])
def bootstrap():
    """Retorna todo o estado inicial da aplicação em uma única chamada."""
    with get_connection() as conn:
        settings, locations, distances, vehicle_types, compatibility = load_full_problem(conn, effective_fleet=False)
        fleet_counts = {
            r["vehicle_type_id"]: r["n"]
            for r in conn.execute(
                "SELECT vehicle_type_id, COUNT(*) AS n FROM vehicles WHERE active = 1 GROUP BY vehicle_type_id"
            ).fetchall()
        }
        for vt in vehicle_types:
            vt["registered_units"] = fleet_counts.get(vt["id"], 0)
        latest = get_latest_solution(conn)
        history = [
            dict(r)
            for r in conn.execute(
                """SELECT id, created_at, solver_name, objective, objective_value, iterations, is_feasible,
                          total_distance, total_cost, total_profit, net_profit,
                          total_driving_time, total_working_time, vehicles_used
                   FROM solutions ORDER BY id DESC LIMIT 12"""
            ).fetchall()
        ]
    return jsonify({
        "settings": settings,
        "locations": locations,
        "distances": distances,
        "vehicle_types": vehicle_types,
        "compatibility": compatibility,
        "latest_solution": latest["data"] if latest else None,
        "history": history,
        "translations": TRANSLATIONS,
        "objectives": OBJECTIVE_META,
    })


@app.route("/api/settings", methods=["PUT"])
def save_settings():
    """Atualiza parâmetros do Console (0. Interface / Parâmetros)."""
    data = request.json or {}
    with get_connection() as conn:
        old = get_settings(conn)
        dist_keys = {"distance_method", "duration_method", "travel_mode", "route_type", "avg_speed"}
        if any(str(data.get(k, old.get(k))) != str(old.get(k)) for k in dist_keys):
            data["distances_dirty"] = "1"
        data["data_dirty"] = "1"
        update_settings(data, conn)
        return jsonify(get_settings(conn))


@app.route("/api/reset", methods=["POST"])
def api_reset():
    """0. Resetar banco (vazio ou com cenário de exemplo)."""
    load_sample = bool((request.json or {}).get("load_sample", False))
    reset_db(load_sample=load_sample)
    if load_sample:
        with get_connection() as conn:
            settings, locations, _, _, _ = load_full_problem(conn)
            rows, _ = populate_distance_matrix(locations, settings)
            conn.executemany(
                "INSERT OR REPLACE INTO distances (origin_id, dest_id, distance, duration) VALUES (?, ?, ?, ?)",
                rows,
            )
    return jsonify({"status": "reset"})


# ----------------- 1. LOCATIONS -----------------
@app.route("/api/locations", methods=["POST"])
def create_location():
    d = request.json
    with get_connection() as conn:
        conn.execute(
            """INSERT INTO locations
               (name, address, latitude, longitude, is_depot, tw_start, tw_end, service_time,
                pickup_amount, delivery_amount, profit, must_visit)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                d["name"],
                d.get("address", ""),
                float(d.get("latitude", 0)),
                float(d.get("longitude", 0)),
                1 if d.get("is_depot") else 0,
                int(d.get("tw_start", 480)),
                int(d.get("tw_end", 1080)),
                int(d.get("service_time", 10)),
                float(d.get("pickup_amount", 0)),
                float(d.get("delivery_amount", 0)),
                float(d.get("profit", 0)),
                d.get("must_visit", "Must be visited"),
            ),
        )
        sync_compatibility(conn)
        update_settings({"distances_dirty": "1", "data_dirty": "1"}, conn)
    return jsonify({"status": "created"}), 201


@app.route("/api/locations/<int:loc_id>", methods=["PUT", "DELETE"])
def modify_location(loc_id):
    with get_connection() as conn:
        if request.method == "DELETE":
            conn.execute("DELETE FROM locations WHERE id = ?", (loc_id,))
        else:
            d = request.json
            conn.execute(
                """UPDATE locations SET
                   name=?, address=?, latitude=?, longitude=?, is_depot=?,
                   tw_start=?, tw_end=?, service_time=?,
                   pickup_amount=?, delivery_amount=?, profit=?, must_visit=?
                   WHERE id=?""",
                (
                    d["name"],
                    d.get("address", ""),
                    float(d.get("latitude", 0)),
                    float(d.get("longitude", 0)),
                    1 if d.get("is_depot") else 0,
                    int(d.get("tw_start", 480)),
                    int(d.get("tw_end", 1080)),
                    int(d.get("service_time", 10)),
                    float(d.get("pickup_amount", 0)),
                    float(d.get("delivery_amount", 0)),
                    float(d.get("profit", 0)),
                    d.get("must_visit", "Must be visited"),
                    loc_id,
                ),
            )
        update_settings({"distances_dirty": "1", "data_dirty": "1"}, conn)
    return jsonify({"status": "ok"})


@app.route("/api/locations/sort", methods=["POST"])
def sort_locations():
    with get_connection() as conn:
        rows = conn.execute("SELECT * FROM locations ORDER BY is_depot DESC, LOWER(name) ASC").fetchall()
        return jsonify({"locations": [dict(r) for r in rows]})


@app.route("/api/locations/geocode", methods=["POST"])
def geocode_locations_endpoint():
    with get_connection() as conn:
        locations = [dict(r) for r in conn.execute("SELECT * FROM locations").fetchall()]
        updated, errors = batch_geocode_locations(locations)
        for loc_id, lat, lon in updated:
            conn.execute("UPDATE locations SET latitude = ?, longitude = ? WHERE id = ?", (lat, lon, loc_id))
        if updated:
            update_settings({"distances_dirty": "1", "data_dirty": "1"}, conn)
    return jsonify({"updated_count": len(updated), "errors": errors})


# ----------------- 2. DISTANCES -----------------
@app.route("/api/distances/populate", methods=["POST"])
def populate_distances_endpoint():
    with get_connection() as conn:
        settings, locations, distances, _, _ = load_full_problem(conn)
        existing = {(d["origin_id"], d["dest_id"]): d for d in distances}
        rows, warnings = populate_distance_matrix(locations, settings, existing_map=existing)
        conn.execute("DELETE FROM distances")
        conn.executemany(
            "INSERT INTO distances (origin_id, dest_id, distance, duration) VALUES (?, ?, ?, ?)",
            rows,
        )
        update_settings({"distances_dirty": "0", "data_dirty": "1"}, conn)
    return jsonify({"count": len(rows), "warnings": warnings})


@app.route("/api/distances", methods=["PUT"])
def update_single_distance():
    d = request.json
    with get_connection() as conn:
        conn.execute(
            """INSERT INTO distances (origin_id, dest_id, distance, duration)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(origin_id, dest_id) DO UPDATE SET distance=excluded.distance, duration=excluded.duration""",
            (int(d["origin_id"]), int(d["dest_id"]), float(d["distance"]), float(d["duration"])),
        )
        update_settings({"data_dirty": "1"}, conn)
    return jsonify({"status": "ok"})


# ----------------- 3. VEHICLES & 3.1 COMPATIBILITY -----------------
@app.route("/api/vehicles", methods=["POST"])
def create_vehicle_type():
    d = request.json
    with get_connection() as conn:
        conn.execute(
            """INSERT INTO vehicle_types
               (name, capacity, fixed_cost, cost_per_unit_distance, duration_multiplier, distance_limit,
                work_start_time, driving_time_limit, working_time_limit, start_depot_id, return_depot_id, num_vehicles)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                d["name"],
                float(d.get("capacity", 100)),
                float(d.get("fixed_cost", 50)),
                float(d.get("cost_per_unit_distance", 2.0)),
                float(d.get("duration_multiplier", 1.0)),
                float(d.get("distance_limit", 500)),
                int(d.get("work_start_time", 480)),
                int(d.get("driving_time_limit", 480)),
                int(d.get("working_time_limit", 600)),
                int(d["start_depot_id"]) if d.get("start_depot_id") else None,
                int(d["return_depot_id"]) if d.get("return_depot_id") else None,
                int(d.get("num_vehicles", 1)),
            ),
        )
        sync_compatibility(conn)
        update_settings({"data_dirty": "1"}, conn)
    return jsonify({"status": "created"}), 201


@app.route("/api/vehicles/<int:vt_id>", methods=["PUT", "DELETE"])
def modify_vehicle_type(vt_id):
    with get_connection() as conn:
        if request.method == "DELETE":
            conn.execute("DELETE FROM vehicle_types WHERE id = ?", (vt_id,))
        else:
            d = request.json
            conn.execute(
                """UPDATE vehicle_types SET
                   name=?, capacity=?, fixed_cost=?, cost_per_unit_distance=?, duration_multiplier=?,
                   distance_limit=?, work_start_time=?, driving_time_limit=?, working_time_limit=?,
                   start_depot_id=?, return_depot_id=?, num_vehicles=?
                   WHERE id=?""",
                (
                    d["name"],
                    float(d.get("capacity", 100)),
                    float(d.get("fixed_cost", 50)),
                    float(d.get("cost_per_unit_distance", 2.0)),
                    float(d.get("duration_multiplier", 1.0)),
                    float(d.get("distance_limit", 500)),
                    int(d.get("work_start_time", 480)),
                    int(d.get("driving_time_limit", 480)),
                    int(d.get("working_time_limit", 600)),
                    int(d["start_depot_id"]) if d.get("start_depot_id") else None,
                    int(d["return_depot_id"]) if d.get("return_depot_id") else None,
                    int(d.get("num_vehicles", 1)),
                    vt_id,
                ),
            )
        update_settings({"data_dirty": "1"}, conn)
    return jsonify({"status": "ok"})


@app.route("/api/compatibility", methods=["PUT"])
def update_compatibility():
    d = request.json
    with get_connection() as conn:
        if d.get("bulk_value") is not None:
            val = 1 if d["bulk_value"] else 0
            conn.execute("UPDATE vehicle_compatibility SET compatible = ?", (val,))
        else:
            conn.execute(
                """INSERT INTO vehicle_compatibility (location_id, vehicle_type_id, compatible)
                   VALUES (?, ?, ?)
                   ON CONFLICT(location_id, vehicle_type_id) DO UPDATE SET compatible = excluded.compatible""",
                (int(d["location_id"]), int(d["vehicle_type_id"]), 1 if d["compatible"] else 0),
            )
        update_settings({"data_dirty": "1"}, conn)
    return jsonify({"status": "ok"})


# ----------------- 4. SOLUTION & 6. SOLVER -----------------
@app.route("/api/feasibility", methods=["POST"])
def feasibility_endpoint():
    payload = request.json or {}
    with get_connection() as conn:
        settings, locations, distances, vehicle_types, compatibility = load_full_problem(conn)
        routes_input = payload.get("routes")
        if routes_input is None:
            latest = get_latest_solution(conn)
            routes_input = latest["data"]["routes"] if latest else []

        result = check_full_solution(routes_input, locations, distances, vehicle_types, compatibility, settings)
        if payload.get("save", False):
            conn.execute(
                """INSERT INTO solutions
                   (solver_name, objective, objective_value, iterations, is_feasible,
                    total_distance, total_cost, total_profit, net_profit,
                    total_driving_time, total_working_time, vehicles_used, solution_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "Manual Edit",
                    result["objective"],
                    result["objective_value"],
                    0,
                    1 if result["is_feasible"] else 0,
                    result["total_distance"],
                    result["total_cost"],
                    result["total_profit"],
                    result["net_profit"],
                    result["total_driving_time"],
                    result["total_working_time"],
                    result["vehicles_used"],
                    json.dumps(result),
                ),
            )
            update_settings({"data_dirty": "0"}, conn)
    return jsonify(result)


@app.route("/api/solver/status", methods=["GET"])
def solver_status():
    return jsonify(SOLVER_STATE)


@app.route("/api/solve", methods=["POST"])
def solve_endpoint():
    """6.1 Executa o solver interno LNS (ou 6.3 Solver Externo) usando o objetivo escolhido pelo usuário."""
    payload = request.json or {}
    mode = payload.get("mode", "internal")

    with get_connection() as conn:
        # Permite sobrescrever objetivo, tempo de CPU e warm_start direto no modal de execução
        quick_updates = {}
        if payload.get("objective") in OBJECTIVE_META:
            quick_updates["objective"] = payload["objective"]
        if payload.get("cpu_time_limit"):
            quick_updates["cpu_time_limit"] = str(payload["cpu_time_limit"])
        if payload.get("warm_start") in ("Yes", "No"):
            quick_updates["warm_start"] = payload["warm_start"]
        if quick_updates:
            update_settings(quick_updates, conn)

        settings, locations, distances, vehicle_types, compatibility = load_full_problem(conn)
        if not distances:
            rows, _ = populate_distance_matrix(locations, settings)
            conn.executemany(
                "INSERT OR REPLACE INTO distances (origin_id, dest_id, distance, duration) VALUES (?, ?, ?, ?)",
                rows,
            )
            distances = [dict(r) for r in conn.execute("SELECT * FROM distances").fetchall()]

        latest = get_latest_solution(conn)
        warm_routes = latest["data"]["routes"] if latest else None

    obj_key = settings.get("objective", "maximize_net_profit")
    obj_label = OBJECTIVE_META.get(obj_key, OBJECTIVE_META["maximize_net_profit"])["label"]
    SOLVER_STATE.update({
        "running": True,
        "iterations": 0,
        "percent": 5,
        "best_display": "-",
        "objective_label": obj_label,
        "message": f"Executando LNS ({obj_label})...",
    })

    def on_progress(it, pct, best_disp):
        SOLVER_STATE.update({"iterations": it, "percent": pct, "best_display": best_disp})

    try:
        if mode == "external":
            result = run_external_solver(locations, distances, vehicle_types, compatibility, settings, warm_routes)
        else:
            result = solve_vrp_lns(
                locations, distances, vehicle_types, compatibility, settings, warm_routes, progress_cb=on_progress
            )
    finally:
        SOLVER_STATE.update({"running": False, "percent": 100, "message": "Concluído"})

    with get_connection() as conn:
        conn.execute(
            """INSERT INTO solutions
               (solver_name, objective, objective_value, iterations, is_feasible,
                total_distance, total_cost, total_profit, net_profit,
                total_driving_time, total_working_time, vehicles_used, solution_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                result.get("solver_name", "Internal LNS"),
                result["objective"],
                result["objective_value"],
                result.get("iterations", 0),
                1 if result["is_feasible"] else 0,
                result["total_distance"],
                result["total_cost"],
                result["total_profit"],
                result["net_profit"],
                result["total_driving_time"],
                result["total_working_time"],
                result["vehicles_used"],
                json.dumps(result),
            ),
        )
        update_settings({"data_dirty": "0", "distances_dirty": "0"}, conn)

    return jsonify(result)


@app.route("/api/solutions/<int:sol_id>", methods=["GET"])
def load_solution_history(sol_id):
    with get_connection() as conn:
        row = conn.execute("SELECT solution_json FROM solutions WHERE id = ?", (sol_id,)).fetchone()
        if not row:
            return jsonify({"error": "Solução não encontrada"}), 404
        return jsonify(json.loads(row["solution_json"]))


@app.route("/api/export/solution.csv", methods=["GET"])
def export_solution_csv():
    latest = get_latest_solution()
    if not latest:
        return Response("Sem solução disponível", status=404)

    output = io.StringIO()
    writer = csv.writer(output, delimiter=";")
    writer.writerow([
        "Objetivo", "Veiculo", "Parada", "Local", "Distancia_Acum", "Tempo_Conducao",
        "Chegada", "Partida", "Jornada_Min", "Entrega_Restante", "Coleta_Acum", "Carga", "Lucro"
    ])
    obj_label = latest["data"].get("objective_label", "Maximizar Lucro Líquido")
    for r in latest["data"]["routes"]:
        for s in r["stops"]:
            writer.writerow([
                obj_label, r["vehicle_label"], s["stop_index"], s["name"], s["distance_travelled"],
                s["driving_time"], s["arrival_str"], s["departure_str"], s["working_time"],
                s["subtractive_delivery"], s["cumulative_pickup"], s["load"], s["profit"]
            ])
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=vrp_solution.csv"},
    )


if __name__ == "__main__":
    init_db(seed_sample=True)
    with get_connection() as conn:
        if conn.execute("SELECT COUNT(*) FROM distances").fetchone()[0] == 0:
            settings, locations, _, _, _ = load_full_problem(conn)
            rows, _ = populate_distance_matrix(locations, settings)
            conn.executemany(
                "INSERT OR REPLACE INTO distances (origin_id, dest_id, distance, duration) VALUES (?, ?, ?, ?)",
                rows,
            )
    app.run(host="127.0.0.1", port=5000, debug=False)
