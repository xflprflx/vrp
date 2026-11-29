import json
import sqlite3
from pathlib import Path

DB_PATH = Path(__file__).parent / "vrp_solver.db"

DEFAULT_SETTINGS = {
    "language": "Português",
    "gis_api_key": "",
    "distance_method": "Bird flight distances (km)",
    "duration_method": "Average vehicle speed",
    "travel_mode": "Driving",
    "route_type": "Fastest",
    "route_detail_level": "3",
    "avg_speed": "60",
    "return_to_depot": "Yes - only once at the end",
    "time_window_type": "Hard",
    "backhauls": "No",
    "objective": "maximize_net_profit",
    "viz_background": "Map",
    "location_labels": "Location names",
    "warm_start": "Yes",
    "show_progress": "Yes",
    "cpu_time_limit": "15",
    "data_dirty": "0",
    "distances_dirty": "0",
}


def get_connection():
    """Abre conexão com SQLite com suporte a chaves estrangeiras e acesso por nome de coluna."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(seed_sample=True):
    """Inicializa o esquema relacional completo equivalente às abas do VRP Spreadsheet Solver v3.8."""
    with get_connection() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS locations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                address TEXT DEFAULT '',
                latitude REAL NOT NULL DEFAULT 0.0,
                longitude REAL NOT NULL DEFAULT 0.0,
                is_depot INTEGER NOT NULL DEFAULT 0,
                tw_start INTEGER NOT NULL DEFAULT 480,
                tw_end INTEGER NOT NULL DEFAULT 1080,
                service_time INTEGER NOT NULL DEFAULT 10,
                pickup_amount REAL NOT NULL DEFAULT 0.0,
                delivery_amount REAL NOT NULL DEFAULT 0.0,
                profit REAL NOT NULL DEFAULT 0.0,
                must_visit TEXT NOT NULL DEFAULT 'Must be visited'
            );

            CREATE TABLE IF NOT EXISTS distances (
                origin_id INTEGER NOT NULL,
                dest_id INTEGER NOT NULL,
                distance REAL NOT NULL DEFAULT 0.0,
                duration REAL NOT NULL DEFAULT 0.0,
                PRIMARY KEY (origin_id, dest_id),
                FOREIGN KEY (origin_id) REFERENCES locations(id) ON DELETE CASCADE,
                FOREIGN KEY (dest_id) REFERENCES locations(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS vehicle_types (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                capacity REAL NOT NULL DEFAULT 100.0,
                fixed_cost REAL NOT NULL DEFAULT 50.0,
                cost_per_unit_distance REAL NOT NULL DEFAULT 2.0,
                duration_multiplier REAL NOT NULL DEFAULT 1.0,
                distance_limit REAL NOT NULL DEFAULT 500.0,
                work_start_time INTEGER NOT NULL DEFAULT 480,
                driving_time_limit INTEGER NOT NULL DEFAULT 480,
                working_time_limit INTEGER NOT NULL DEFAULT 600,
                start_depot_id INTEGER,
                return_depot_id INTEGER,
                num_vehicles INTEGER NOT NULL DEFAULT 2,
                FOREIGN KEY (start_depot_id) REFERENCES locations(id) ON DELETE SET NULL,
                FOREIGN KEY (return_depot_id) REFERENCES locations(id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS vehicle_compatibility (
                location_id INTEGER NOT NULL,
                vehicle_type_id INTEGER NOT NULL,
                compatible INTEGER NOT NULL DEFAULT 1,
                PRIMARY KEY (location_id, vehicle_type_id),
                FOREIGN KEY (location_id) REFERENCES locations(id) ON DELETE CASCADE,
                FOREIGN KEY (vehicle_type_id) REFERENCES vehicle_types(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS solutions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                solver_name TEXT DEFAULT 'Internal LNS',
                objective TEXT DEFAULT 'maximize_net_profit',
                objective_value REAL DEFAULT 0.0,
                iterations INTEGER DEFAULT 0,
                is_feasible INTEGER DEFAULT 1,
                total_distance REAL DEFAULT 0.0,
                total_cost REAL DEFAULT 0.0,
                total_profit REAL DEFAULT 0.0,
                net_profit REAL DEFAULT 0.0,
                total_driving_time REAL DEFAULT 0.0,
                total_working_time REAL DEFAULT 0.0,
                vehicles_used INTEGER DEFAULT 0,
                solution_json TEXT NOT NULL
            );
        """)

        # Migração segura caso um banco antigo seja aberto
        existing_cols = {r["name"] for r in conn.execute("PRAGMA table_info(solutions)").fetchall()}
        migrations = [
            ("objective", "TEXT DEFAULT 'maximize_net_profit'"),
            ("objective_value", "REAL DEFAULT 0.0"),
            ("total_driving_time", "REAL DEFAULT 0.0"),
            ("total_working_time", "REAL DEFAULT 0.0"),
            ("vehicles_used", "INTEGER DEFAULT 0"),
        ]
        for col, col_def in migrations:
            if col not in existing_cols:
                conn.execute(f"ALTER TABLE solutions ADD COLUMN {col} {col_def}")

        for k, v in DEFAULT_SETTINGS.items():
            conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))

        if seed_sample:
            count = conn.execute("SELECT COUNT(*) FROM locations").fetchone()[0]
            if count == 0:
                seed_sample_data(conn)


def seed_sample_data(conn):
    """Insere um cenário completo de demonstração (2 depósitos, 8 clientes, 2 tipos de veículos)."""
    conn.executemany(
        """INSERT INTO locations
           (name, address, latitude, longitude, is_depot, tw_start, tw_end, service_time, pickup_amount, delivery_amount, profit, must_visit)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        [
            ("Depósito Centro", "Centro Histórico, Porto Alegre, RS", -30.0346, -51.2177, 1, 480, 1080, 0, 0, 0, 0, "Must be visited"),
            ("Depósito Zona Norte", "Sarandi, Porto Alegre, RS", -29.9912, -51.1325, 1, 480, 1080, 0, 0, 0, 0, "Must be visited"),
            ("Cliente 01 - Moinhos", "Moinhos de Vento, Porto Alegre, RS", -30.0258, -51.2026, 0, 510, 720, 15, 0, 18, 120, "Must be visited"),
            ("Cliente 02 - Menino Deus", "Menino Deus, Porto Alegre, RS", -30.0522, -51.2248, 0, 540, 840, 10, 5, 12, 95, "Must be visited"),
            ("Cliente 03 - Cristal", "Cristal, Porto Alegre, RS", -30.0835, -51.2460, 0, 540, 900, 15, 0, 22, 140, "Must be visited"),
            ("Cliente 04 - Higienópolis", "Higienópolis, Porto Alegre, RS", -30.0145, -51.1865, 0, 500, 780, 10, 8, 10, 110, "Must be visited"),
            ("Cliente 05 - Jardim Carvalho", "Jardim Carvalho, Porto Alegre, RS", -30.0510, -51.1580, 0, 540, 960, 12, 0, 15, 105, "Must be visited"),
            ("Cliente 06 - Navegantes", "Navegantes, Porto Alegre, RS", -30.0020, -51.1980, 0, 480, 900, 20, 12, 0, 85, "May be visited"),
            ("Cliente 07 - Cavalhada", "Cavalhada, Porto Alegre, RS", -30.1020, -51.2280, 0, 600, 960, 15, 0, 25, 150, "Must be visited"),
            ("Cliente 08 - Passo d'Areia", "Passo d'Areia, Porto Alegre, RS", -30.0120, -51.1590, 0, 540, 840, 10, 6, 14, 130, "May be visited"),
        ],
    )

    depots = conn.execute("SELECT id FROM locations WHERE is_depot = 1 ORDER BY id ASC").fetchall()
    d1, d2 = depots[0]["id"], depots[1]["id"]

    conn.executemany(
        """INSERT INTO vehicle_types
           (name, capacity, fixed_cost, cost_per_unit_distance, duration_multiplier, distance_limit,
            work_start_time, driving_time_limit, working_time_limit, start_depot_id, return_depot_id, num_vehicles)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        [
            ("Fiorino (Leve)", 45, 45.0, 2.20, 1.0, 250.0, 480, 360, 480, d1, d1, 2),
            ("VUC (Médio)", 90, 85.0, 3.40, 1.15, 350.0, 480, 420, 540, d2, d2, 1),
        ],
    )

    sync_compatibility(conn)


def sync_compatibility(conn):
    """Garante que todos os pares (local, tipo de veículo) existam na tabela de compatibilidade."""
    conn.execute("""
        INSERT OR IGNORE INTO vehicle_compatibility (location_id, vehicle_type_id, compatible)
        SELECT l.id, v.id, 1
        FROM locations l
        CROSS JOIN vehicle_types v
    """)


def reset_db(load_sample=False):
    """Limpa todas as tabelas do banco e restaura configurações padrão (0. Reset)."""
    with get_connection() as conn:
        conn.executescript("""
            DELETE FROM solutions;
            DELETE FROM vehicle_compatibility;
            DELETE FROM distances;
            DELETE FROM vehicle_types;
            DELETE FROM locations;
            DELETE FROM settings;
            DELETE FROM sqlite_sequence;
        """)
        for k, v in DEFAULT_SETTINGS.items():
            conn.execute("INSERT INTO settings (key, value) VALUES (?, ?)", (k, v))
        if load_sample:
            seed_sample_data(conn)


def get_settings(conn=None):
    """Retorna o dicionário de parâmetros do Console."""
    close = False
    if conn is None:
        conn = get_connection()
        close = True
    try:
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
        data = dict(DEFAULT_SETTINGS)
        for r in rows:
            data[r["key"]] = r["value"]
        return data
    finally:
        if close:
            conn.close()


def update_settings(updates, conn=None):
    """Atualiza um ou mais parâmetros no Console."""
    close = False
    if conn is None:
        conn = get_connection()
        close = True
    try:
        for k, v in updates.items():
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (k, str(v)),
            )
        conn.commit()
    finally:
        if close:
            conn.close()


def get_latest_solution(conn=None):
    """Retorna a última solução salva no banco de dados, ou None."""
    close = False
    if conn is None:
        conn = get_connection()
        close = True
    try:
        row = conn.execute("SELECT * FROM solutions ORDER BY id DESC LIMIT 1").fetchone()
        if not row:
            return None
        d = dict(row)
        d["data"] = json.loads(d["solution_json"])
        return d
    finally:
        if close:
            conn.close()
