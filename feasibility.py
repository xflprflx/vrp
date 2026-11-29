"""Verificação completa de viabilidade de dados e solução (6.2 Feasibility Check) + cálculo das funções objetivo."""

OBJECTIVE_META = {
    "maximize_net_profit": {
        "label": "Maximizar Lucro Líquido",
        "short": "Lucro Líq.",
        "unit": "R$",
        "direction": "max",
        "description": "Maximiza (Lucro Coletado - Custo Total - Penalidade de Atraso). Ideal para Prize-Collecting VRP.",
    },
    "minimize_cost": {
        "label": "Minimizar Custo Total",
        "short": "Custo Total",
        "unit": "R$",
        "direction": "min",
        "description": "Minimiza a soma de custos fixos por veículo + custo por unidade de distância.",
    },
    "minimize_distance": {
        "label": "Minimizar Distância Total",
        "short": "Distância",
        "unit": "km/mi",
        "direction": "min",
        "description": "Minimiza a quilometragem total percorrida por toda a frota.",
    },
    "minimize_driving_time": {
        "label": "Minimizar Tempo de Condução",
        "short": "Condução",
        "unit": "min",
        "direction": "min",
        "description": "Minimiza o tempo total gasto dirigindo em deslocamento.",
    },
    "minimize_working_time": {
        "label": "Minimizar Tempo de Jornada Total",
        "short": "Jornada",
        "unit": "min",
        "direction": "min",
        "description": "Minimiza a soma das jornadas (deslocamento + espera + serviço) de todos os veículos.",
    },
    "minimize_vehicles": {
        "label": "Minimizar Número de Veículos",
        "short": "Veículos",
        "unit": "veíc.",
        "direction": "min",
        "description": "Reduz ao mínimo a quantidade de veículos usados, usando menor custo como desempate.",
    },
    "minimize_makespan": {
        "label": "Minimizar Maior Rota (Balanceamento)",
        "short": "Makespan",
        "unit": "min",
        "direction": "min",
        "description": "Minimiza a duração da rota mais longa para equilibrar a carga de trabalho entre motoristas.",
    },
}


def format_minutes(minutes):
    """Converte minutos desde 00:00 para HH:MM."""
    total = int(round(minutes))
    h, m = divmod(max(total, 0), 60)
    return f"{h:02d}:{m:02d}"


def route_objective_score(ev, objective):
    """Retorna um score 'quanto maior, melhor' para avaliação incremental de uma rota individual."""
    pen = ev.get("soft_tw_penalty", 0.0)
    used = 1 if any(not s["is_depot"] for s in ev.get("stops", [])) else 0
    if objective == "minimize_cost":
        return -(ev["cost"] + pen)
    if objective == "minimize_distance":
        return -(ev["distance"] + pen)
    if objective == "minimize_driving_time":
        return -(ev["driving_time"] + pen)
    if objective == "minimize_working_time":
        return -(ev["working_time"] + pen)
    if objective == "minimize_vehicles":
        return -(used * 100_000.0 + ev["cost"] + pen)
    if objective == "minimize_makespan":
        # Para rota individual, penaliza quadrático/linear para incentivar rotas mais curtas e balanceadas
        return -(ev["working_time"] + 0.01 * ev["distance"] + pen)
    # Padrão: maximize_net_profit
    return ev["net_profit"]


def solution_objective_metrics(summary, objective):
    """
    Calcula (objective_value, score_higher_is_better, formatted_display) para a solução completa.
    """
    pen = summary["total_soft_penalty"]
    if objective == "minimize_cost":
        val = round(summary["total_cost"] + pen, 2)
        return val, -val, f"R$ {val:.2f}"
    if objective == "minimize_distance":
        val = round(summary["total_distance"], 2)
        return val, -(val + pen), f"{val:.2f}"
    if objective == "minimize_driving_time":
        val = round(summary["total_driving_time"], 1)
        return val, -(val + pen), f"{val:.1f} min"
    if objective == "minimize_working_time":
        val = round(summary["total_working_time"], 1)
        return val, -(val + pen), f"{val:.1f} min"
    if objective == "minimize_vehicles":
        val = int(summary["vehicles_used"])
        score = -(val * 100_000.0 + summary["total_cost"] + pen)
        return float(val), score, f"{val} veículo(s)"
    if objective == "minimize_makespan":
        val = round(summary["max_working_time"], 1)
        score = -(val * 100.0 + summary["total_working_time"] * 0.1 + pen)
        return val, score, f"{val:.1f} min"

    # Padrão: maximize_net_profit
    val = round(summary["net_profit"], 2)
    return val, val, f"R$ {val:.2f}"


def build_lookup_maps(locations, distances, vehicle_types, compatibility):
    """Constrói estruturas de acesso rápido para validação e otimização."""
    loc_map = {loc["id"]: loc for loc in locations}
    dist_map = {(d["origin_id"], d["dest_id"]): (float(d["distance"]), float(d["duration"])) for d in distances}
    vt_map = {vt["id"]: vt for vt in vehicle_types}
    compat_map = {(c["location_id"], c["vehicle_type_id"]): bool(c["compatible"]) for c in compatibility}
    return loc_map, dist_map, vt_map, compat_map


def check_data_feasibility(locations, distances, vehicle_types, compatibility, settings):
    """Valida a consistência dos dados de entrada antes de executar o solver."""
    issues = []
    loc_map, dist_map, vt_map, compat_map = build_lookup_maps(locations, distances, vehicle_types, compatibility)

    seen_names = set()
    for loc in locations:
        if loc["name"] in seen_names:
            issues.append(f"Nome duplicado: '{loc['name']}' foi usado para vários locais.")
        seen_names.add(loc["name"])

    depots = [l for l in locations if l["is_depot"] == 1]
    customers = [l for l in locations if l["is_depot"] == 0]

    if not depots:
        issues.append("Nenhum depósito cadastrado. Cadastre pelo menos 1 depósito.")
    if not customers:
        issues.append("Nenhum cliente cadastrado.")
    if not vehicle_types or sum(int(vt["num_vehicles"]) for vt in vehicle_types) == 0:
        issues.append("Deve haver pelo menos um veículo disponível.")

    max_cap = max((float(vt["capacity"]) for vt in vehicle_types if int(vt["num_vehicles"]) > 0), default=0.0)
    total_fleet_cap = sum(float(vt["capacity"]) * int(vt["num_vehicles"]) for vt in vehicle_types)
    backhauls = settings.get("backhauls", "No") == "Yes"
    multi_trip = settings.get("return_to_depot") == "Yes - may do so multiple times"

    mandatory_delivery = 0.0
    mandatory_pickup = 0.0

    for cust in customers:
        cid = cust["id"]
        if cust["tw_end"] < cust["tw_start"]:
            issues.append(f"Janela de tempo inválida em '{cust['name']}': fim anterior ao início.")
        if cust["service_time"] < 0:
            issues.append(f"Tempo de serviço negativo em '{cust['name']}'.")
        if cust["delivery_amount"] < 0 or cust["pickup_amount"] < 0:
            issues.append(f"Valor de coleta/entrega negativo em '{cust['name']}'.")
        if backhauls and cust["delivery_amount"] > 0 and cust["pickup_amount"] > 0:
            issues.append(
                f"'{cust['name']}' solicita coleta e entrega simultâneas, o que conflita com a opção Backhauls = Sim."
            )

        if cust["must_visit"] != "Don't visit":
            if max_cap > 0 and (cust["delivery_amount"] > max_cap or cust["pickup_amount"] > max_cap):
                issues.append(f"Demanda/coleta de '{cust['name']}' é grande demais para caber em qualquer veículo.")

            if vehicle_types:
                has_compat = any(
                    compat_map.get((cid, vt["id"]), True) and int(vt["num_vehicles"]) > 0
                    for vt in vehicle_types
                )
                if not has_compat:
                    issues.append(f"'{cust['name']}' não é compatível com nenhum tipo de veículo disponível.")

        if cust["must_visit"] == "Must be visited":
            mandatory_delivery += float(cust["delivery_amount"])
            mandatory_pickup += float(cust["pickup_amount"])

    if not multi_trip and vehicle_types:
        if mandatory_delivery > total_fleet_cap:
            issues.append(
                f"A capacidade total da frota ({total_fleet_cap:.1f}) é insuficiente para a entrega obrigatória ({mandatory_delivery:.1f})."
            )
        if mandatory_pickup > total_fleet_cap:
            issues.append(
                f"A capacidade total da frota ({total_fleet_cap:.1f}) é insuficiente para a coleta obrigatória ({mandatory_pickup:.1f})."
            )

    missing_pairs = 0
    for o in locations:
        for d in locations:
            if o["id"] != d["id"] and (o["id"], d["id"]) not in dist_map:
                missing_pairs += 1
    if missing_pairs > 0:
        issues.append(f"Existem {missing_pairs} pares sem distância calculada. Execute '2.2 Calcular Distâncias'.")

    return issues


def evaluate_route(stop_ids, vt, loc_map, dist_map, compat_map, settings):
    """
    Avalia detalhadamente uma rota (incluindo múltiplas viagens, coleta/entrega simultânea,
    backhauls, janelas de tempo Hard/Soft, limites de distância, condução e jornada).
    """
    issues = []
    if not stop_ids:
        return {
            "stops": [],
            "distance": 0.0,
            "driving_time": 0.0,
            "working_time": 0.0,
            "cost": 0.0,
            "profit": 0.0,
            "net_profit": 0.0,
            "issues": [],
            "soft_tw_penalty": 0.0,
        }

    return_mode = settings.get("return_to_depot", "Yes - only once at the end")
    tw_type = settings.get("time_window_type", "Hard")
    backhauls = settings.get("backhauls", "No") == "Yes"

    start_depot_id = vt["start_depot_id"]
    return_depot_id = vt["return_depot_id"] or start_depot_id
    capacity = float(vt["capacity"])
    dur_mult = float(vt["duration_multiplier"] or 1.0)
    dist_limit = float(vt["distance_limit"])
    drv_limit = float(vt["driving_time_limit"])
    wrk_limit = float(vt["working_time_limit"])
    work_start = float(vt["work_start_time"])

    trip_deliveries = []
    current_trip_del = 0.0
    for idx, lid in enumerate(stop_ids):
        loc = loc_map[lid]
        if idx > 0 and loc["is_depot"] == 1:
            trip_deliveries.append(current_trip_del)
            current_trip_del = 0.0
        elif loc["is_depot"] == 0:
            current_trip_del += float(loc["delivery_amount"])
    trip_deliveries.append(current_trip_del)

    if start_depot_id and stop_ids[0] != start_depot_id:
        issues.append(f"Veículo '{vt['name']}' não inicia no seu depósito inicial.")

    if return_mode == "Yes - only once at the end":
        if return_depot_id and stop_ids[-1] != return_depot_id:
            issues.append(f"Veículo '{vt['name']}' deve retornar ao depósito '{loc_map[return_depot_id]['name']}'.")
        mid_depots = [lid for lid in stop_ids[1:-1] if loc_map[lid]["is_depot"] == 1]
        if mid_depots:
            issues.append(f"Veículo '{vt['name']}' retornou ao depósito mais de uma vez (modo permite apenas 1 retorno no final).")
    elif return_mode == "Yes - may do so multiple times":
        if return_depot_id and stop_ids[-1] != return_depot_id:
            issues.append(f"Veículo '{vt['name']}' deve encerrar a jornada no depósito de retorno.")

    cum_dist = 0.0
    cum_drv = 0.0
    current_time = work_start
    trip_idx = 0
    sub_delivery = trip_deliveries[0] if trip_deliveries else 0.0
    cum_pickup = 0.0
    total_profit = 0.0
    soft_tw_penalty = 0.0
    seen_pickup_in_trip = False

    stops_detail = []
    for idx, lid in enumerate(stop_ids):
        loc = loc_map[lid]
        if idx > 0:
            prev_id = stop_ids[idx - 1]
            leg_dist, leg_dur = dist_map.get((prev_id, lid), (0.0, 0.0))
            leg_dur_adj = leg_dur * dur_mult
            cum_dist += leg_dist
            cum_drv += leg_dur_adj
            current_time += leg_dur_adj

        arrival_time = current_time
        service_start = max(arrival_time, float(loc["tw_start"]))

        if arrival_time > float(loc["tw_end"]) + 1e-6:
            lateness = arrival_time - float(loc["tw_end"])
            if tw_type == "Hard":
                if idx == len(stop_ids) - 1 and loc["is_depot"] == 1:
                    issues.append(f"Veículo '{vt['name']}' retorna ao depósito após a janela de tempo ({format_minutes(arrival_time)} > {format_minutes(loc['tw_end'])}).")
                else:
                    issues.append(f"Parada '{loc['name']}' visitada após a janela de tempo ({format_minutes(arrival_time)} > {format_minutes(loc['tw_end'])}).")
            else:
                soft_tw_penalty += lateness * 1.0

        if loc["is_depot"] == 0 and not compat_map.get((lid, vt["id"]), True):
            issues.append(f"Veículo '{vt['name']}' visita local incompatível '{loc['name']}'.")

        if loc["is_depot"] == 1:
            if idx > 0:
                trip_idx += 1
                sub_delivery = trip_deliveries[trip_idx] if trip_idx < len(trip_deliveries) else 0.0
                cum_pickup = 0.0
                seen_pickup_in_trip = False
        else:
            del_amt = float(loc["delivery_amount"])
            pic_amt = float(loc["pickup_amount"])

            if backhauls:
                if del_amt > 0 and seen_pickup_in_trip:
                    issues.append(f"Violação de Backhaul em '{loc['name']}': entrega visitada após coleta.")
                if pic_amt > 0:
                    seen_pickup_in_trip = True

            sub_delivery -= del_amt
            cum_pickup += pic_amt
            total_profit += float(loc["profit"])

        current_load = sub_delivery + cum_pickup
        if current_load > capacity + 1e-6:
            issues.append(f"Veículo '{vt['name']}' excede a capacidade ({current_load:.1f} > {capacity:.1f}) na parada '{loc['name']}'.")
        if sub_delivery < -1e-6:
            issues.append(f"Entrega subtrativa negativa na parada '{loc['name']}'.")

        if loc["is_depot"] == 1:
            # Retorno intermediário ao depósito (multi-viagem): aplica o tempo de recarga do depósito
            is_reload = 0 < idx < len(stop_ids) - 1
            stop_service = float(loc["service_time"] or 0) if is_reload else 0.0
        else:
            stop_service = float(loc["service_time"])
        departure_time = service_start + stop_service
        working_time = departure_time - work_start

        stops_detail.append({
            "stop_index": idx,
            "location_id": lid,
            "order_id": loc.get("order_id"),
            "name": loc["name"],
            "is_depot": bool(loc["is_depot"]),
            "lat": loc["latitude"],
            "lng": loc["longitude"],
            "distance_travelled": round(cum_dist, 2),
            "driving_time": round(cum_drv, 2),
            "arrival_time": round(arrival_time, 1),
            "arrival_str": format_minutes(arrival_time),
            "departure_time": round(departure_time, 1),
            "departure_str": format_minutes(departure_time),
            "working_time": round(working_time, 2),
            "subtractive_delivery": round(max(sub_delivery, 0.0), 2),
            "cumulative_pickup": round(cum_pickup, 2),
            "load": round(current_load, 2),
            "profit": float(loc["profit"]) if loc["is_depot"] == 0 else 0.0,
            "tw_start": loc["tw_start"],
            "tw_end": loc["tw_end"],
            "service_time": loc["service_time"],
            "pickup_amount": loc["pickup_amount"],
            "delivery_amount": loc["delivery_amount"],
        })
        current_time = departure_time

    total_working = current_time - work_start
    if cum_dist > dist_limit + 1e-6:
        issues.append(f"Veículo '{vt['name']}' excede o limite de distância ({cum_dist:.1f} > {dist_limit:.1f}).")
    if cum_drv > drv_limit + 1e-6:
        issues.append(f"Veículo '{vt['name']}' excede o limite de tempo de condução ({cum_drv:.1f} > {drv_limit:.1f} min).")
    if total_working > wrk_limit + 1e-6:
        issues.append(f"Veículo '{vt['name']}' excede o limite de jornada ({total_working:.1f} > {wrk_limit:.1f} min).")

    has_customers = any(loc_map[lid]["is_depot"] == 0 for lid in stop_ids)
    cost = (float(vt["fixed_cost"]) + cum_dist * float(vt["cost_per_unit_distance"])) if has_customers else 0.0
    net_profit = total_profit - cost - soft_tw_penalty

    return {
        "stops": stops_detail,
        "distance": round(cum_dist, 2),
        "driving_time": round(cum_drv, 2),
        "working_time": round(total_working, 2),
        "cost": round(cost, 2),
        "profit": round(total_profit, 2),
        "net_profit": round(net_profit, 2),
        "soft_tw_penalty": round(soft_tw_penalty, 2),
        "issues": issues,
    }


def check_full_solution(routes_input, locations, distances, vehicle_types, compatibility, settings):
    """
    Executa a verificação completa (dados + todas as rotas + cobertura de visitas obrigatórias/proibidas)
    e calcula todas as métricas e a função objetivo escolhida.
    """
    objective = settings.get("objective", "maximize_net_profit")
    if objective not in OBJECTIVE_META:
        objective = "maximize_net_profit"

    data_issues = check_data_feasibility(locations, distances, vehicle_types, compatibility, settings)
    loc_map, dist_map, vt_map, compat_map = build_lookup_maps(locations, distances, vehicle_types, compatibility)

    visit_counts = {loc["id"]: 0 for loc in locations if loc["is_depot"] == 0}
    route_issues = []
    evaluated_routes = []

    total_distance = 0.0
    total_cost = 0.0
    total_profit = 0.0
    total_net_profit = 0.0
    total_driving_time = 0.0
    total_working_time = 0.0
    total_soft_penalty = 0.0
    max_working_time = 0.0
    vehicles_used = 0

    for r in routes_input:
        vt = vt_map.get(r["vehicle_type_id"])
        if not vt:
            route_issues.append(f"Tipo de veículo inválido na rota '{r.get('vehicle_label')}'.")
            continue
        stop_ids = [int(x) for x in r.get("stop_ids", []) if int(x) in loc_map]
        has_cust = False
        for lid in stop_ids:
            if loc_map[lid]["is_depot"] == 0:
                visit_counts[lid] = visit_counts.get(lid, 0) + 1
                has_cust = True

        ev = evaluate_route(stop_ids, vt, loc_map, dist_map, compat_map, settings)
        for iss in ev["issues"]:
            route_issues.append(f"[{r.get('vehicle_label', vt['name'])}] {iss}")

        if has_cust:
            vehicles_used += 1
            max_working_time = max(max_working_time, ev["working_time"])

        total_distance += ev["distance"]
        total_cost += ev["cost"]
        total_profit += ev["profit"]
        total_net_profit += ev["net_profit"]
        total_driving_time += ev["driving_time"]
        total_working_time += ev["working_time"]
        total_soft_penalty += ev["soft_tw_penalty"]

        evaluated_routes.append({
            "vehicle_label": r.get("vehicle_label", vt["name"]),
            "vehicle_type_id": vt["id"],
            "vehicle_id": r.get("vehicle_id"),
            "plate": r.get("plate", ""),
            "driver_name": r.get("driver_name", ""),
            "vehicle_type_name": vt["name"],
            "capacity": vt["capacity"],
            "stop_ids": stop_ids,
            **ev,
        })

    unvisited_mandatory = []
    unvisited_optional = []
    for loc in locations:
        if loc["is_depot"] == 1:
            continue
        cnt = visit_counts.get(loc["id"], 0)
        rule = loc["must_visit"]
        if rule == "Must be visited" and cnt != 1:
            route_issues.append(f"'{loc['name']}' deve ser visitado exatamente 1 vez (visitas atuais: {cnt}).")
            if cnt == 0:
                unvisited_mandatory.append(loc["name"])
        elif rule == "Don't visit" and cnt > 0:
            route_issues.append(f"'{loc['name']}' está marcado como 'Não visitar', mas foi visitado {cnt} vez(es).")
        elif rule == "May be visited":
            if cnt > 1:
                route_issues.append(f"'{loc['name']}' foi visitado mais de uma vez ({cnt}).")
            elif cnt == 0:
                unvisited_optional.append(loc["name"])

    all_issues = data_issues + route_issues
    summary = {
        "total_distance": round(total_distance, 2),
        "total_cost": round(total_cost, 2),
        "total_profit": round(total_profit, 2),
        "net_profit": round(total_net_profit, 2),
        "total_driving_time": round(total_driving_time, 1),
        "total_working_time": round(total_working_time, 1),
        "max_working_time": round(max_working_time, 1),
        "total_soft_penalty": round(total_soft_penalty, 2),
        "vehicles_used": vehicles_used,
    }
    obj_val, obj_score, obj_display = solution_objective_metrics(summary, objective)

    return {
        "is_feasible": len(all_issues) == 0,
        "issues": all_issues,
        "objective": objective,
        "objective_label": OBJECTIVE_META[objective]["label"],
        "objective_value": obj_val,
        "objective_display": obj_display,
        "objective_score": obj_score,
        **summary,
        "routes": evaluated_routes,
        "unvisited_mandatory": unvisited_mandatory,
        "unvisited_optional": unvisited_optional,
    }
