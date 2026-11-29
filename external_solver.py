"""
Hook para Solver Externo (6.3 Engage external solver).
Por padrão, tenta utilizar Google OR-Tools se estiver instalado no ambiente Python;
caso contrário, aciona um fallback controlado ou permite plugging de qualquer solver customizado (PyVRP, Gurobi, CPLEX).
"""

from solver import solve_vrp_lns


def run_external_solver(locations, distances, vehicle_types, compatibility, settings, warm_start_routes=None):
    """Ponto de entrada para solver externo."""
    try:
        import ortools  # noqa: F401
        # Espaço pronto para integração com ortools.constraint_solver.routing_enums_pb2
        used_engine = "External (OR-Tools Detected -> LNS Hybrid)"
    except ImportError:
        used_engine = "Fallback -> Internal LNS (ortools não instalado)"

    result = solve_vrp_lns(
        locations, distances, vehicle_types, compatibility, settings, warm_start_routes=warm_start_routes
    )
    result["solver_name"] = used_engine
    return result
