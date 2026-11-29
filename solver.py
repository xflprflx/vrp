"""Motor de otimização Large Neighborhood Search (LNS) completo com suporte a múltiplas funções objetivo."""

import copy
import random
import time
from feasibility import (
    build_lookup_maps,
    check_full_solution,
    evaluate_route,
    route_objective_score,
)


def build_empty_fleet(vehicle_types, locations):
    """Expande os tipos de veículos em instâncias individuais respeitando num_vehicles."""
    depots = [l["id"] for l in locations if l["is_depot"] == 1]
    default_depot = depots[0] if depots else None
    fleet = []
    for vt in vehicle_types:
        sd = vt["start_depot_id"] or default_depot
        rd = vt["return_depot_id"] or sd
        units = vt.get("units")
        if units is not None:
            # Frota cadastrada: uma instância por placa disponível (com motorista vinculado)
            for u in units:
                label = u["plate"] + (f" · {u['driver_name']}" if u.get("driver_name") else "")
                fleet.append({
                    "vehicle_label": label,
                    "vehicle_type_id": vt["id"],
                    "vehicle_id": u["id"],
                    "plate": u["plate"],
                    "driver_name": u.get("driver_name") or "",
                    "start_depot_id": sd,
                    "return_depot_id": rd,
                    "stop_ids": [],
                })
            continue
        for idx in range(1, int(vt["num_vehicles"]) + 1):
            fleet.append({
                "vehicle_label": f"{vt['name']} #{idx}",
                "vehicle_type_id": vt["id"],
                "start_depot_id": sd,
                "return_depot_id": rd,
                "stop_ids": [],
            })
    return fleet


def normalize_stops(customer_seq, start_depot_id, return_depot_id, return_mode):
    """Monta a sequência completa de paradas (com depósito inicial e, se aplicável, retorno)."""
    if not customer_seq:
        return []
    seq = [start_depot_id] + list(customer_seq)
    if return_mode in ("Yes - only once at the end", "Yes - may do so multiple times"):
        if seq[-1] != return_depot_id:
            seq.append(return_depot_id)
    return seq


def insert_customer_best_pos(route_obj, cid, vt, loc_map, dist_map, compat_map, settings):
    """Testa todas as posições de inserção viáveis e retorna a melhor conforme a função objetivo."""
    if not compat_map.get((cid, vt["id"]), True):
        return None

    return_mode = settings.get("return_to_depot", "Yes - only once at the end")
    objective = settings.get("objective", "maximize_net_profit")
    sd = route_obj["start_depot_id"]
    rd = route_obj["return_depot_id"]

    current_stops = route_obj["stop_ids"]
    if not current_stops:
        inner = []
        base_score = 0.0
    else:
        inner = current_stops[1:-1] if return_mode != "No" and current_stops[-1] == rd else current_stops[1:]
        base_ev = evaluate_route(current_stops, vt, loc_map, dist_map, compat_map, settings)
        base_score = route_objective_score(base_ev, objective)

    best_candidate = None
    best_delta = float("-inf")

    for pos in range(len(inner) + 1):
        cand_inner = inner[:pos] + [cid] + inner[pos:]
        cand_stops = normalize_stops(cand_inner, sd, rd, return_mode)
        ev = evaluate_route(cand_stops, vt, loc_map, dist_map, compat_map, settings)
        if not ev["issues"]:
            cand_score = route_objective_score(ev, objective)
            delta = cand_score - base_score
            if delta > best_delta:
                best_delta = delta
                best_candidate = (cand_stops, cand_score, delta)

        # Suporte a Multi-Trip: tenta inserir retorno ao depósito antes do cliente
        if return_mode == "Yes - may do so multiple times" and inner and pos == len(inner):
            cand_mt = inner + [sd, cid]
            cand_stops_mt = normalize_stops(cand_mt, sd, rd, return_mode)
            ev_mt = evaluate_route(cand_stops_mt, vt, loc_map, dist_map, compat_map, settings)
            if not ev_mt["issues"]:
                cand_score = route_objective_score(ev_mt, objective)
                delta = cand_score - base_score
                if delta > best_delta:
                    best_delta = delta
                    best_candidate = (cand_stops_mt, cand_score, delta)

    return best_candidate


def two_opt_route(route_obj, vt, loc_map, dist_map, compat_map, settings):
    """Refina uma rota individual via 2-Opt preservando viabilidade e otimizando o objetivo escolhido."""
    stops = route_obj["stop_ids"]
    if len(stops) < 5:
        return
    return_mode = settings.get("return_to_depot", "Yes - only once at the end")
    objective = settings.get("objective", "maximize_net_profit")
    end_idx = len(stops) - 1 if return_mode != "No" else len(stops)

    best_stops = stops[:]
    best_ev = evaluate_route(best_stops, vt, loc_map, dist_map, compat_map, settings)
    if best_ev["issues"]:
        return
    best_score = route_objective_score(best_ev, objective)

    improved = True
    while improved:
        improved = False
        for i in range(1, end_idx - 1):
            for j in range(i + 2, end_idx + 1):
                cand = best_stops[:i] + best_stops[i:j][::-1] + best_stops[j:]
                ev = evaluate_route(cand, vt, loc_map, dist_map, compat_map, settings)
                if not ev["issues"]:
                    cand_score = route_objective_score(ev, objective)
                    if cand_score > best_score + 1e-6:
                        best_stops = cand
                        best_ev = ev
                        best_score = cand_score
                        improved = True
                        break
            if improved:
                break

    route_obj["stop_ids"] = best_stops


def repair_solution(fleet, unvisited_ids, loc_map, dist_map, vt_map, compat_map, settings, randomize=False):
    """Insere clientes não visitados usando heurística gulosa/randomizada guiada pela função objetivo."""
    objective = settings.get("objective", "maximize_net_profit")
    mandatory = [cid for cid in unvisited_ids if loc_map[cid]["must_visit"] == "Must be visited"]
    optional = [cid for cid in unvisited_ids if loc_map[cid]["must_visit"] == "May be visited"]

    if randomize:
        random.shuffle(mandatory)
        random.shuffle(optional)
    else:
        mandatory.sort(key=lambda c: (loc_map[c]["tw_end"], -(loc_map[c]["delivery_amount"] + loc_map[c]["pickup_amount"])))
        optional.sort(key=lambda c: -loc_map[c]["profit"])

    # Em objetivos de minimização pura, clientes opcionais ("May be visited") só entram se melhorarem o score (o que nunca ocorre);
    # em maximize_net_profit, entram sempre que gerarem lucro líquido positivo.
    groups = [(mandatory, False), (optional, True)]
    for group, require_positive in groups:
        for cid in group:
            best_choice = None
            best_metric = float("-inf")
            for r_idx, r in enumerate(fleet):
                vt = vt_map[r["vehicle_type_id"]]
                res = insert_customer_best_pos(r, cid, vt, loc_map, dist_map, compat_map, settings)
                if res is not None:
                    cand_stops, cand_score, delta = res
                    # Para minimize_makespan, prefere o veículo que ficar com menor jornada final
                    metric = cand_score if objective == "minimize_makespan" else delta
                    if metric > best_metric:
                        best_metric = metric
                        best_choice = (r_idx, cand_stops, delta)

            if best_choice is not None:
                if not require_positive or best_choice[2] > 0:
                    fleet[best_choice[0]]["stop_ids"] = best_choice[1]


def destroy_solution(fleet, loc_map, dist_map, settings, ratio=0.3):
    """Operador Destroy do LNS: remove um subconjunto de clientes (random, worst ou shaw)."""
    assigned = []
    for r_idx, r in enumerate(fleet):
        for s in r["stop_ids"]:
            if loc_map[s]["is_depot"] == 0:
                assigned.append((r_idx, s))

    if not assigned:
        return []

    k = max(1, int(round(len(assigned) * ratio)))
    strategy = random.choice(["random", "worst", "shaw"])
    removed_ids = set()

    if strategy == "random":
        chosen = random.sample(assigned, min(k, len(assigned)))
        removed_ids = {cid for _, cid in chosen}
    elif strategy == "worst":
        scored = []
        for r_idx, r in enumerate(fleet):
            stops = r["stop_ids"]
            for i in range(1, len(stops) - 1):
                cid = stops[i]
                if loc_map[cid]["is_depot"] == 1:
                    continue
                d_prev = dist_map.get((stops[i - 1], cid), (0, 0))[0]
                d_next = dist_map.get((cid, stops[i + 1]), (0, 0))[0]
                d_skip = dist_map.get((stops[i - 1], stops[i + 1]), (0, 0))[0]
                saving = d_prev + d_next - d_skip
                scored.append((saving, cid))
        scored.sort(reverse=True)
        removed_ids = {cid for _, cid in scored[:k]}
    else:
        seed_cid = random.choice(assigned)[1]
        others = sorted(
            {cid for _, cid in assigned},
            key=lambda c: dist_map.get((seed_cid, c), (99999, 0))[0],
        )
        removed_ids = set(others[:k])

    return_mode = settings.get("return_to_depot", "Yes - only once at the end")
    for r in fleet:
        if not r["stop_ids"]:
            continue
        sd = r["start_depot_id"]
        rd = r["return_depot_id"]
        filtered = [lid for lid in r["stop_ids"] if lid not in removed_ids]
        cleaned = []
        for lid in filtered:
            if cleaned and loc_map[lid]["is_depot"] == 1 and loc_map[cleaned[-1]]["is_depot"] == 1:
                continue
            cleaned.append(lid)
        has_cust = any(loc_map[lid]["is_depot"] == 0 for lid in cleaned)
        if not has_cust:
            r["stop_ids"] = []
        else:
            inner = cleaned[1:-1] if return_mode != "No" and cleaned[-1] == rd else cleaned[1:]
            while inner and loc_map[inner[0]]["is_depot"] == 1:
                inner.pop(0)
            while inner and loc_map[inner[-1]]["is_depot"] == 1:
                inner.pop()
            r["stop_ids"] = normalize_stops(inner, sd, rd, return_mode)

    return list(removed_ids)


def score_solution(eval_res):
    """Função objetivo lexicográfica global: prioriza viabilidade e depois o objetivo escolhido."""
    penalty = len(eval_res["issues"]) * 10_000_000.0 + len(eval_res["unvisited_mandatory"]) * 5_000_000.0
    return eval_res["objective_score"] - penalty


def solve_vrp_lns(locations, distances, vehicle_types, compatibility, settings, warm_start_routes=None, progress_cb=None):
    """Executa o algoritmo Large Neighborhood Search (LNS) respeitando objetivo e limite de tempo de CPU."""
    loc_map, dist_map, vt_map, compat_map = build_lookup_maps(locations, distances, vehicle_types, compatibility)
    time_limit = max(1.0, float(settings.get("cpu_time_limit", 10) or 10))
    use_warm = settings.get("warm_start", "Yes") == "Yes" and warm_start_routes

    all_elig_customers = [
        loc["id"] for loc in locations
        if loc["is_depot"] == 0 and loc["must_visit"] != "Don't visit"
    ]

    fleet = build_empty_fleet(vehicle_types, locations)
    if use_warm:
        for i, wr in enumerate(warm_start_routes):
            if (
                i < len(fleet)
                and wr.get("vehicle_type_id") == fleet[i]["vehicle_type_id"]
                and wr.get("vehicle_id") == fleet[i].get("vehicle_id")
            ):
                fleet[i]["stop_ids"] = [lid for lid in wr.get("stop_ids", []) if lid in loc_map]
        visited = {lid for r in fleet for lid in r["stop_ids"] if lid in loc_map and loc_map[lid]["is_depot"] == 0}
        remaining = [cid for cid in all_elig_customers if cid not in visited]
        repair_solution(fleet, remaining, loc_map, dist_map, vt_map, compat_map, settings, randomize=False)
    else:
        repair_solution(fleet, all_elig_customers, loc_map, dist_map, vt_map, compat_map, settings, randomize=False)

    for r in fleet:
        two_opt_route(r, vt_map[r["vehicle_type_id"]], loc_map, dist_map, compat_map, settings)

    best_fleet = copy.deepcopy(fleet)
    best_eval = check_full_solution(best_fleet, locations, distances, vehicle_types, compatibility, settings)
    best_score = score_solution(best_eval)

    current_fleet = copy.deepcopy(best_fleet)
    start_time = time.time()
    iterations = 0

    while (time.time() - start_time) < time_limit:
        iterations += 1
        candidate = copy.deepcopy(current_fleet)
        ratio = random.uniform(0.15, 0.45)
        destroy_solution(candidate, loc_map, dist_map, settings, ratio=ratio)

        visited = {lid for r in candidate for lid in r["stop_ids"] if loc_map[lid]["is_depot"] == 0}
        unvisited = [cid for cid in all_elig_customers if cid not in visited]
        repair_solution(candidate, unvisited, loc_map, dist_map, vt_map, compat_map, settings, randomize=True)

        for r in candidate:
            two_opt_route(r, vt_map[r["vehicle_type_id"]], loc_map, dist_map, compat_map, settings)

        cand_eval = check_full_solution(candidate, locations, distances, vehicle_types, compatibility, settings)
        cand_score = score_solution(cand_eval)

        if cand_score > best_score + 1e-6:
            best_fleet = candidate
            best_eval = cand_eval
            best_score = cand_score
            current_fleet = copy.deepcopy(candidate)
        elif random.random() < 0.05:
            current_fleet = candidate

        if progress_cb and iterations % 10 == 0:
            elapsed = time.time() - start_time
            progress_cb(iterations, min(100, int((elapsed / time_limit) * 100)), best_eval["objective_display"])

        if len(all_elig_customers) <= 3 and iterations >= 50:
            break

    best_eval["iterations"] = iterations
    best_eval["elapsed_seconds"] = round(time.time() - start_time, 2)
    best_eval["solver_name"] = "Internal LNS"
    return best_eval
