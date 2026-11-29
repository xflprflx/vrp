"""
API operacional: pedidos, importação Excel/CSV, frota (placas, motoristas, turnos) e planos de rota.

A mesma blueprint é registrada duas vezes:
  - /api/ops : usada pela interface web local;
  - /api/v1  : API de integração (ERP, e-commerce, WMS). Se a variável de ambiente VRP_API_TOKEN
               estiver definida, exige o cabeçalho "Authorization: Bearer <token>" ou "X-API-Key: <token>".
"""

import hmac
import os
import sqlite3

from flask import Blueprint, Response, jsonify, request

from database import get_connection, get_settings
from operations import (
    ORDER_STATUSES,
    ValidationError,
    build_orders_template,
    commit_plan,
    delete_order,
    discard_routing,
    export_plan_xlsx,
    get_order,
    get_plan,
    get_shift,
    import_orders_file,
    list_fleet_units,
    list_orders,
    list_plans,
    load_orders_for_routing,
    orders_summary,
    parse_date,
    parse_time_minutes,
    patch_order,
    routing_preview,
    routing_review,
    undo_plan,
    upsert_orders,
)

bp = Blueprint("ops", __name__)
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@bp.before_request
def check_token():
    if request.blueprint != "api_v1":
        return None
    token = os.environ.get("VRP_API_TOKEN", "").strip()
    if not token:
        return None
    sent = request.headers.get("X-API-Key", "")
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        sent = auth[7:].strip()
    if not sent or not hmac.compare_digest(sent, token):
        return jsonify({"error": "Token de API inválido ou ausente."}), 401
    return None


@bp.errorhandler(ValidationError)
def handle_validation(exc):
    return jsonify({"error": str(exc)}), 400


@bp.errorhandler(sqlite3.IntegrityError)
def handle_integrity(exc):
    msg = str(exc)
    if "UNIQUE" in msg and "plate" in msg:
        msg = "Placa já cadastrada."
    elif "UNIQUE" in msg and "shifts.name" in msg:
        msg = "Já existe um turno com esse nome."
    return jsonify({"error": msg}), 409


def body():
    data = request.get_json(silent=True)
    return {} if data is None else data


# ============================================================
# Pedidos
# ============================================================
@bp.route("/orders", methods=["GET"])
def api_list_orders():
    with get_connection() as conn:
        orders = list_orders(
            conn,
            date=parse_date(request.args.get("date"), "date"),
            date_to=parse_date(request.args.get("date_to"), "date_to"),
            status=request.args.get("status"),
            shift_id=request.args.get("shift_id"),
            search=request.args.get("q"),
            limit=min(int(request.args.get("limit", 2000)), 10000),
        )
    return jsonify({"count": len(orders), "orders": orders})


@bp.route("/orders", methods=["POST"])
def api_create_orders():
    """
    Recebe um pedido ou um lote. Formatos aceitos:
      {"order_number": "123", ...}  |  [{...}, {...}]  |  {"orders": [...], "default_date": "2026-11-30"}
    Reenvio com o mesmo número atualiza o pedido enquanto ele estiver órfão (ou com falha).
    """
    data = body()
    default_date = None
    if isinstance(data, dict) and isinstance(data.get("orders"), list):
        default_date = parse_date(data.get("default_date"), "default_date")
        items = data["orders"]
    elif isinstance(data, list):
        items = data
    elif isinstance(data, dict) and data:
        items = [data]
    else:
        raise ValidationError("Envie um pedido (objeto JSON) ou uma lista em 'orders'.")
    with get_connection() as conn:
        result = upsert_orders(conn, items, source="api", default_date=default_date)
    ok = result["created"] + result["updated"]
    status = 201 if ok and not result["errors"] else (200 if ok else 400)
    return jsonify(result), status


@bp.route("/orders/import", methods=["POST"])
def api_import_orders():
    file = request.files.get("file")
    if not file or not file.filename:
        raise ValidationError("Envie o arquivo no campo 'file' (multipart/form-data).")
    default_date = parse_date(request.form.get("default_date"), "default_date")
    with get_connection() as conn:
        result = import_orders_file(conn, file.filename, file.read(), default_date=default_date)
    return jsonify(result), (200 if result["created"] + result["updated"] else 400)


@bp.route("/orders/template.xlsx", methods=["GET"])
def api_orders_template():
    return Response(
        build_orders_template(),
        mimetype=XLSX_MIME,
        headers={"Content-Disposition": "attachment; filename=modelo_pedidos.xlsx"},
    )


@bp.route("/orders/summary", methods=["GET"])
def api_orders_summary():
    date = parse_date(request.args.get("date"), "date")
    if not date:
        raise ValidationError("Informe ?date=AAAA-MM-DD.")
    with get_connection() as conn:
        return jsonify(orders_summary(conn, date))


@bp.route("/orders/<path:order_number>", methods=["GET"])
def api_get_order(order_number):
    with get_connection() as conn:
        order = get_order(conn, order_number)
    if not order:
        return jsonify({"error": "Pedido não encontrado."}), 404
    return jsonify(order)


@bp.route("/orders/<path:order_number>", methods=["PATCH", "PUT"])
def api_patch_order(order_number):
    with get_connection() as conn:
        order = patch_order(conn, order_number, body())
    if not order:
        return jsonify({"error": "Pedido não encontrado."}), 404
    return jsonify(order)


@bp.route("/orders/<path:order_number>", methods=["DELETE"])
def api_delete_order(order_number):
    hard = request.args.get("hard") in ("1", "true", "yes")
    with get_connection() as conn:
        result = delete_order(conn, order_number, hard=hard)
    if not result:
        return jsonify({"error": "Pedido não encontrado."}), 404
    return jsonify(result)


@bp.route("/order-statuses", methods=["GET"])
def api_order_statuses():
    return jsonify(ORDER_STATUSES)


# ============================================================
# Roteirização (carga dos órfãos -> solver -> confirmação)
# ============================================================
@bp.route("/routing/context", methods=["GET"])
def api_routing_context():
    with get_connection() as conn:
        settings = get_settings(conn)
        shift = get_shift(conn, settings.get("planning_shift_id"))
        loaded = conn.execute(
            """SELECT COUNT(*) AS total, SUM(CASE WHEN o.status = 'pending' THEN 1 ELSE 0 END) AS pending
               FROM locations l JOIN orders o ON o.id = l.order_id"""
        ).fetchone()
        latest = conn.execute("SELECT COALESCE(MAX(id), 0) FROM solutions").fetchone()[0]
    return jsonify({
        "planning_date": settings.get("planning_date") or None,
        "shift": shift,
        "loaded_orders": loaded["total"] or 0,
        "loaded_pending": loaded["pending"] or 0,
        "has_new_solution": latest > int(settings.get("planning_solution_floor") or 0),
        "return_to_depot": settings.get("return_to_depot"),
    })


@bp.route("/routing/load", methods=["POST"])
def api_routing_load():
    d = body()
    with get_connection() as conn:
        result = load_orders_for_routing(
            conn,
            date=d.get("date"),
            shift_id=d.get("shift_id"),
            include_overdue=bool(d.get("include_overdue", True)),
            replace_customers=bool(d.get("replace_customers", True)),
            multi_trip=bool(d.get("multi_trip", True)),
            geocode=bool(d.get("geocode", True)),
            order_numbers=d.get("order_numbers") or None,
        )
    return jsonify(result)


@bp.route("/routing/preview", methods=["GET"])
def api_routing_preview():
    with get_connection() as conn:
        return jsonify(routing_preview(
            conn,
            date=request.args.get("date"),
            shift_id=request.args.get("shift_id") or None,
            include_overdue=request.args.get("include_overdue", "1") not in ("0", "false"),
        ))


@bp.route("/routing/review", methods=["GET"])
def api_routing_review():
    with get_connection() as conn:
        return jsonify(routing_review(conn))


@bp.route("/routing/discard", methods=["POST"])
def api_routing_discard():
    with get_connection() as conn:
        return jsonify(discard_routing(conn))


@bp.route("/routing/commit", methods=["POST"])
def api_routing_commit():
    with get_connection() as conn:
        return jsonify(commit_plan(conn)), 201


@bp.route("/plans", methods=["GET"])
def api_list_plans():
    with get_connection() as conn:
        return jsonify({"plans": list_plans(conn, date=parse_date(request.args.get("date"), "date"))})


@bp.route("/plans/<int:plan_id>", methods=["GET"])
def api_get_plan(plan_id):
    with get_connection() as conn:
        plan = get_plan(conn, plan_id)
    if not plan:
        return jsonify({"error": "Plano não encontrado."}), 404
    return jsonify(plan)


@bp.route("/plans/<int:plan_id>", methods=["DELETE"])
def api_undo_plan(plan_id):
    with get_connection() as conn:
        result = undo_plan(conn, plan_id)
    if result is None:
        return jsonify({"error": "Plano não encontrado."}), 404
    return jsonify(result)


@bp.route("/plans/<int:plan_id>/export.xlsx", methods=["GET"])
def api_export_plan(plan_id):
    with get_connection() as conn:
        content, filename = export_plan_xlsx(conn, plan_id)
    if content is None:
        return jsonify({"error": "Plano não encontrado."}), 404
    return Response(content, mimetype=XLSX_MIME, headers={"Content-Disposition": f"attachment; filename={filename}"})


# ============================================================
# Cadastros: turnos, motoristas e veículos (placas)
# ============================================================
def _bool(v, default=True):
    if v is None:
        return 1 if default else 0
    if isinstance(v, str):
        return 0 if v.strip().lower() in ("0", "false", "nao", "não", "no", "") else 1
    return 1 if v else 0


def _opt_int(v):
    return None if v in (None, "", "null") else int(v)


def _text(d, key):
    v = d.get(key)
    return "" if v is None else str(v).strip()


def clean_shift(d):
    name = _text(d, "name")
    if not name:
        raise ValidationError("Nome do turno é obrigatório.")
    start = parse_time_minutes(d.get("start_time"), "início")
    end = parse_time_minutes(d.get("end_time"), "fim")
    if start is None or end is None:
        raise ValidationError("Informe início e fim do turno (HH:MM).")
    return {"name": name, "start_time": start % 1440, "end_time": end % 1440, "active": _bool(d.get("active"))}


def clean_driver(d):
    name = _text(d, "name")
    if not name:
        raise ValidationError("Nome do motorista é obrigatório.")
    out = {k: _text(d, k) for k in ("document", "license_number", "license_category", "phone", "notes")}
    out["license_expiry"] = parse_date(d.get("license_expiry"), "validade CNH") or ""
    out.update({"name": name, "active": _bool(d.get("active"))})
    return out


def clean_vehicle(conn, d):
    plate = "".join(ch for ch in _text(d, "plate").upper() if ch.isalnum())
    if not plate:
        raise ValidationError("Placa é obrigatória.")
    vt_id = _opt_int(d.get("vehicle_type_id"))
    if vt_id is None or not conn.execute("SELECT 1 FROM vehicle_types WHERE id = ?", (vt_id,)).fetchone():
        raise ValidationError("Selecione um tipo de veículo válido (capacidade, custos e limites vêm do tipo).")
    driver_id = _opt_int(d.get("driver_id"))
    if driver_id is not None and not conn.execute("SELECT 1 FROM drivers WHERE id = ?", (driver_id,)).fetchone():
        raise ValidationError("Motorista não encontrado.")
    shift_id = _opt_int(d.get("shift_id"))
    if shift_id is not None and not get_shift(conn, shift_id):
        raise ValidationError("Turno não encontrado.")
    year = _opt_int(d.get("year"))
    return {"plate": plate, "vehicle_type_id": vt_id, "driver_id": driver_id, "shift_id": shift_id,
            "model": _text(d, "model"), "year": year, "active": _bool(d.get("active")), "notes": _text(d, "notes")}


RESOURCES = {
    "shifts": ("shifts", lambda conn, d: clean_shift(d), "SELECT * FROM shifts ORDER BY start_time, name"),
    "drivers": ("drivers", lambda conn, d: clean_driver(d), "SELECT * FROM drivers ORDER BY name"),
    "vehicles": ("vehicles", clean_vehicle, None),
}


def _list_resource(conn, name):
    if name == "vehicles":
        return list_fleet_units(conn)
    return [dict(r) for r in conn.execute(RESOURCES[name][2]).fetchall()]


def _make_crud(name):
    table, cleaner, _ = RESOURCES[name]

    def collection():
        with get_connection() as conn:
            if request.method == "GET":
                return jsonify({name: _list_resource(conn, name)})
            data = cleaner(conn, body())
            cols = list(data)
            cur = conn.execute(
                f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                [data[c] for c in cols],
            )
            new_id = cur.lastrowid
            item = next(x for x in _list_resource(conn, name) if x["id"] == new_id)
        return jsonify(item), 201

    def item(item_id):
        with get_connection() as conn:
            if not conn.execute(f"SELECT 1 FROM {table} WHERE id = ?", (item_id,)).fetchone():
                return jsonify({"error": "Registro não encontrado."}), 404
            if request.method == "GET":
                return jsonify(next(x for x in _list_resource(conn, name) if x["id"] == item_id))
            if request.method == "DELETE":
                conn.execute(f"DELETE FROM {table} WHERE id = ?", (item_id,))
                return jsonify({"status": "deleted"})
            data = cleaner(conn, body())
            conn.execute(
                f"UPDATE {table} SET {', '.join(f'{c} = ?' for c in data)} WHERE id = ?",
                list(data.values()) + [item_id],
            )
            return jsonify(next(x for x in _list_resource(conn, name) if x["id"] == item_id))

    bp.add_url_rule(f"/{name}", f"{name}_collection", collection, methods=["GET", "POST"])
    bp.add_url_rule(f"/{name}/<int:item_id>", f"{name}_item", item, methods=["GET", "PUT", "DELETE"])


for _name in RESOURCES:
    _make_crud(_name)


@bp.route("/vehicle-types", methods=["GET"])
def api_vehicle_types():
    with get_connection() as conn:
        return jsonify({"vehicle_types": [dict(r) for r in conn.execute("SELECT * FROM vehicle_types ORDER BY id")]})


@bp.route("/fleet/effective", methods=["GET"])
def api_effective_fleet():
    """Frota que o solver usará no contexto atual (placas disponíveis no turno de planejamento)."""
    from operations import apply_fleet

    with get_connection() as conn:
        settings = get_settings(conn)
        vts = [dict(r) for r in conn.execute("SELECT * FROM vehicle_types ORDER BY id").fetchall()]
        eff = apply_fleet(conn, vts, settings)
    return jsonify({"vehicle_types": eff})
