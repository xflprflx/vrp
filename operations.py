"""
Camada operacional do VRP: pedidos (destinos), frota cadastrada e planos de rota.

Fluxo diário:
  1. Pedidos chegam via API (/api/v1/orders) ou upload de Excel/CSV e ficam com status
     'pending' (órfãos) até a roteirização.
  2. O operador escolhe data + turno e carrega os pedidos órfãos na planilha de locais.
  3. O solver roteiriza usando a frota cadastrada (placas/motoristas disponíveis no turno),
     permitindo várias viagens (rotas) por veículo no mesmo turno.
  4. O plano é confirmado: pedidos roteirizados recebem placa, motorista, nº da viagem e ETA;
     os que não couberam continuam órfãos para o próximo turno/dia.
"""

import csv
import datetime as dt
import io
import re
import time
import unicodedata

from database import get_latest_solution, get_settings, sync_compatibility, update_settings
from feasibility import format_minutes
from geo_service import geocode_address, populate_distance_matrix

ORDER_STATUSES = {
    "pending": "Órfão (aguardando roteirização)",
    "routed": "Roteirizado",
    "delivered": "Entregue",
    "failed": "Falha na entrega",
    "cancelled": "Cancelado",
}
# Pedidos nesses status podem ser reenviados/atualizados pela integração (reentrega volta a 'pending').
UPSERT_ALLOWED_STATUSES = ("pending", "failed")

MUST_VISIT_VALUES = ("Must be visited", "May be visited", "Don't visit")
MULTI_TRIP_MODE = "Yes - may do so multiple times"

ORDER_FIELDS = (
    "order_number", "customer_name", "address", "latitude", "longitude", "delivery_date", "shift_id",
    "tw_start", "tw_end", "service_time", "delivery_amount", "pickup_amount", "value", "must_visit",
    "phone", "notes",
)

# Cabeçalhos aceitos (planilha ou JSON) -> campo canônico. Comparação sem acento/maiúsculas.
FIELD_ALIASES = {
    "order_number": ["order_number", "pedido", "numero_pedido", "num_pedido", "nro_pedido", "n_pedido",
                     "no_pedido", "id_pedido", "cod_pedido", "codigo_pedido", "order", "order_id", "nf", "nota_fiscal"],
    "customer_name": ["customer_name", "cliente", "nome", "nome_cliente", "destinatario", "razao_social", "customer", "name"],
    "address": ["address", "endereco", "endereco_completo", "endereco_entrega"],
    "latitude": ["latitude", "lat"],
    "longitude": ["longitude", "lon", "lng", "long"],
    "delivery_date": ["delivery_date", "data", "data_entrega", "dt_entrega", "data_prevista", "date"],
    "shift": ["shift", "shift_id", "turno"],
    "tw_start": ["tw_start", "janela_inicio", "inicio_janela", "hora_inicio", "janela_de", "horario_inicio"],
    "tw_end": ["tw_end", "janela_fim", "fim_janela", "hora_fim", "janela_ate", "horario_fim"],
    "service_time": ["service_time", "tempo_servico", "tempo_descarga", "tempo_atendimento", "tempo_parada"],
    "delivery_amount": ["delivery_amount", "quantidade", "qtd", "qtde", "volume", "volumes", "peso", "carga",
                        "entrega", "demanda", "demand"],
    "pickup_amount": ["pickup_amount", "coleta", "qtd_coleta", "pickup"],
    "value": ["value", "valor", "valor_pedido", "valor_frete", "lucro", "receita", "profit"],
    "must_visit": ["must_visit", "obrigatorio", "obrigatoria", "prioridade_visita"],
    "phone": ["phone", "telefone", "fone", "celular", "contato"],
    "notes": ["notes", "observacao", "observacoes", "obs", "comentario"],
    # Partes de endereço: usadas para montar 'address' quando a coluna completa não existe
    "_street": ["rua", "logradouro", "street"],
    "_number": ["numero", "num", "number"],
    "_complement": ["complemento"],
    "_district": ["bairro", "district"],
    "_city": ["cidade", "municipio", "city"],
    "_state": ["uf", "estado", "state"],
    "_zip": ["cep", "zip", "zipcode"],
}
_ALIAS_LOOKUP = {alias: field for field, aliases in FIELD_ALIASES.items() for alias in aliases}

TEMPLATE_COLUMNS = [
    ("pedido", "Número do pedido (obrigatório, único)", "PED-1001"),
    ("cliente", "Nome do cliente / destinatário", "Mercado Bom Preço"),
    ("endereco", "Endereço completo (usado para geocodificar se não houver lat/lon)", "Av. Ipiranga, 1000, Porto Alegre, RS"),
    ("latitude", "Opcional", -30.0450),
    ("longitude", "Opcional", -51.2090),
    ("data_entrega", "dd/mm/aaaa (vazio = data padrão do upload)", None),
    ("turno", "Nome do turno (vazio = qualquer turno)", "Manhã"),
    ("janela_inicio", "HH:MM (vazio = início do turno)", "08:00"),
    ("janela_fim", "HH:MM (vazio = fim do turno)", "12:00"),
    ("tempo_servico", "Minutos de descarga", 10),
    ("quantidade", "Carga a entregar (mesma unidade da capacidade do veículo)", 12),
    ("coleta", "Carga a coletar", 0),
    ("valor", "Valor/receita do pedido (R$)", 150.0),
    ("obrigatorio", "sim / não", "sim"),
    ("telefone", "Contato", "(51) 3333-0000"),
    ("observacoes", "Livre", "Entregar na doca 2"),
]


class ValidationError(ValueError):
    pass


# ============================================================
# Conversores tolerantes (formatos brasileiros + tipos do Excel)
# ============================================================
def normalize_key(text):
    text = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"[^a-z0-9]+", "_", text.strip().lower())
    return text.strip("_")


def is_blank(value):
    return value is None or (isinstance(value, str) and not value.strip())


def parse_number(value, field, default=None):
    if is_blank(value):
        return default
    if isinstance(value, bool):
        raise ValidationError(f"{field}: valor numérico inválido ({value!r}).")
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace("R$", "").replace(" ", "")
    if "," in text:
        text = text.replace(".", "").replace(",", ".")  # 1.234,56 -> 1234.56
    try:
        return float(text)
    except ValueError:
        raise ValidationError(f"{field}: valor numérico inválido ({value!r}).")


def parse_date(value, field="delivery_date"):
    if is_blank(value):
        return None
    if isinstance(value, dt.datetime):
        return value.date().isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    if isinstance(value, (int, float)):
        # Número serial do Excel (dias desde 1899-12-30)
        return (dt.date(1899, 12, 30) + dt.timedelta(days=int(value))).isoformat()
    text = str(value).strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d/%m/%y", "%d-%m-%Y", "%d.%m.%Y", "%Y/%m/%d"):
        try:
            return dt.datetime.strptime(text[:10] if fmt == "%Y-%m-%d" else text, fmt).date().isoformat()
        except ValueError:
            continue
    raise ValidationError(f"{field}: data inválida ({value!r}). Use dd/mm/aaaa ou aaaa-mm-dd.")


def parse_time_minutes(value, field):
    """Aceita 'HH:MM', datetime.time, fração de dia do Excel (0-1), horas (<=24) ou minutos."""
    if is_blank(value):
        return None
    if isinstance(value, dt.datetime):
        return value.hour * 60 + value.minute
    if isinstance(value, dt.time):
        return value.hour * 60 + value.minute
    if isinstance(value, dt.timedelta):
        return int(value.total_seconds() // 60)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if 0 <= value < 1:
            return int(round(value * 1440))
        if value <= 24:
            return int(round(value * 60))
        return int(round(value))
    text = str(value).strip().lower().replace("h", ":")
    m = re.fullmatch(r"(\d{1,2}):?(\d{2})?(?::\d{2})?", text.rstrip(":"))
    if m:
        h, mi = int(m.group(1)), int(m.group(2) or 0)
        if h <= 47 and mi < 60:
            return h * 60 + mi
    try:
        return parse_time_minutes(float(text.replace(",", ".")), field)
    except ValueError:
        raise ValidationError(f"{field}: horário inválido ({value!r}). Use HH:MM.")


def parse_must_visit(value):
    if is_blank(value):
        return None
    if isinstance(value, bool):
        return "Must be visited" if value else "May be visited"
    if str(value) in MUST_VISIT_VALUES:
        return str(value)
    key = normalize_key(value)
    if key in ("sim", "s", "yes", "y", "true", "1", "x", "obrigatorio", "must", "must_be_visited"):
        return "Must be visited"
    if key in ("nao", "n", "no", "false", "0", "opcional", "may", "may_be_visited"):
        return "May be visited"
    if key in ("nao_visitar", "dont_visit", "don_t_visit", "bloqueado"):
        return "Don't visit"
    raise ValidationError(f"obrigatorio: valor inválido ({value!r}). Use sim/não.")


def resolve_shift(conn, value):
    if is_blank(value):
        return None
    rows = conn.execute("SELECT id, name FROM shifts").fetchall()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        for r in rows:
            if r["id"] == int(value):
                return r["id"]
    key = normalize_key(value)
    for r in rows:
        if normalize_key(r["name"]) == key or str(r["id"]) == str(value).strip():
            return r["id"]
    raise ValidationError(f"turno: '{value}' não cadastrado (turnos: {', '.join(r['name'] for r in rows)}).")


def canonicalize_keys(raw):
    """Mapeia as chaves de entrada (PT/EN, com ou sem acento) para os campos canônicos."""
    out = {}
    for k, v in (raw or {}).items():
        field = _ALIAS_LOOKUP.get(normalize_key(k))
        if field and (field not in out or is_blank(out[field])):
            out[field] = v
    if is_blank(out.get("address")):
        parts = [out.get("_street"), out.get("_number"), out.get("_complement"), out.get("_district"),
                 out.get("_city"), out.get("_state"), out.get("_zip")]
        parts = [str(p).strip() for p in parts if not is_blank(p)]
        if parts:
            out["address"] = ", ".join(parts)
    return {k: v for k, v in out.items() if not k.startswith("_")}


def normalize_order(conn, raw, default_date=None, partial=False):
    """
    Valida e converte um pedido recebido (API ou planilha) para o formato do banco.
    partial=True (PATCH) converte apenas os campos presentes.
    """
    data = canonicalize_keys(raw)
    clean = {}

    def present(field):
        return field in data

    if not partial or "order_number" in data:
        num = data.get("order_number")
        if isinstance(num, float) and num.is_integer():
            num = int(num)
        num = "" if num is None else str(num).strip()
        if not num:
            raise ValidationError("pedido: número do pedido é obrigatório.")
        clean["order_number"] = num

    if present("customer_name"):
        clean["customer_name"] = "" if is_blank(data["customer_name"]) else str(data["customer_name"]).strip()
    if present("address"):
        clean["address"] = "" if is_blank(data["address"]) else str(data["address"]).strip()

    for f in ("latitude", "longitude"):
        if present(f):
            clean[f] = parse_number(data[f], f)
    if clean.get("latitude") is not None and not -90 <= clean["latitude"] <= 90:
        raise ValidationError("latitude: fora do intervalo -90..90.")
    if clean.get("longitude") is not None and not -180 <= clean["longitude"] <= 180:
        raise ValidationError("longitude: fora do intervalo -180..180.")
    if clean.get("latitude") == 0 and clean.get("longitude") == 0:
        clean["latitude"] = clean["longitude"] = None

    if present("delivery_date") or not partial:
        date = parse_date(data.get("delivery_date"))
        if date is None and not partial:
            date = default_date or dt.date.today().isoformat()
        if date is not None:
            clean["delivery_date"] = date

    if present("shift"):
        clean["shift_id"] = resolve_shift(conn, data["shift"])

    for f in ("tw_start", "tw_end"):
        if present(f):
            clean[f] = parse_time_minutes(data[f], f)
    if clean.get("tw_start") is not None and clean.get("tw_end") is not None and clean["tw_end"] < clean["tw_start"]:
        raise ValidationError("janela: horário final menor que o inicial.")

    if present("service_time"):
        st = parse_number(data["service_time"], "tempo_servico")
        if st is not None:
            clean["service_time"] = int(round(st))
    for f, label in (("delivery_amount", "quantidade"), ("pickup_amount", "coleta"), ("value", "valor")):
        if present(f):
            v = parse_number(data[f], label)
            if v is not None:
                if v < 0:
                    raise ValidationError(f"{label}: não pode ser negativo.")
                clean[f] = v
    if present("must_visit"):
        mv = parse_must_visit(data["must_visit"])
        if mv:
            clean["must_visit"] = mv
    for f in ("phone", "notes"):
        if present(f):
            clean[f] = "" if is_blank(data[f]) else str(data[f]).strip()

    if not partial and is_blank(clean.get("address")) and clean.get("latitude") is None:
        raise ValidationError("informe o endereço ou latitude/longitude do destino.")
    return clean


# ============================================================
# Pedidos
# ============================================================
def upsert_orders(conn, items, source="api", default_date=None):
    """
    Cria ou atualiza pedidos pelo número. Pedidos já roteirizados/entregues/cancelados não são alterados.
    Retorna resumo com criados, atualizados e erros por linha.
    """
    created, updated, errors = [], [], []
    seen = set()
    for idx, raw in enumerate(items):
        ref = idx + 1
        try:
            if not isinstance(raw, dict):
                raise ValidationError("cada pedido deve ser um objeto JSON.")
            clean = normalize_order(conn, raw, default_date=default_date)
            num = clean["order_number"]
            if num in seen:
                raise ValidationError(f"pedido {num} repetido no mesmo envio.")
            seen.add(num)

            existing = conn.execute("SELECT id, status FROM orders WHERE order_number = ?", (num,)).fetchone()
            if existing:
                if existing["status"] not in UPSERT_ALLOWED_STATUSES:
                    raise ValidationError(
                        f"pedido {num} já está '{ORDER_STATUSES[existing['status']]}' e não pode ser alterado por reenvio."
                    )
                cols = [k for k in clean if k != "order_number"]
                conn.execute(
                    f"UPDATE orders SET {', '.join(f'{c} = ?' for c in cols)}, status = 'pending', plan_id = NULL, "
                    f"source = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                    [clean[c] for c in cols] + [source, existing["id"]],
                )
                updated.append(num)
            else:
                cols = list(clean.keys()) + ["source"]
                conn.execute(
                    f"INSERT INTO orders ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                    [clean[c] for c in clean] + [source],
                )
                created.append(num)
        except ValidationError as exc:
            num = None
            if isinstance(raw, dict):
                num = canonicalize_keys(raw).get("order_number")
            errors.append({"row": ref, "order_number": None if num is None else str(num), "error": str(exc)})
    return {"created": len(created), "updated": len(updated), "errors": errors,
            "created_numbers": created, "updated_numbers": updated}


ORDER_SELECT = """
    SELECT o.*, s.name AS shift_name,
           ps.plate, ps.driver_name, ps.vehicle_label, ps.trip_number, ps.stop_sequence,
           ps.arrival_time AS eta
    FROM orders o
    LEFT JOIN shifts s ON s.id = o.shift_id
    LEFT JOIN plan_stops ps ON ps.plan_id = o.plan_id AND ps.order_id = o.id
"""


def serialize_order(row):
    d = dict(row)
    d["status_label"] = ORDER_STATUSES.get(d["status"], d["status"])
    d["tw_start_str"] = format_minutes(d["tw_start"]) if d.get("tw_start") is not None else None
    d["tw_end_str"] = format_minutes(d["tw_end"]) if d.get("tw_end") is not None else None
    d["eta_str"] = format_minutes(d["eta"]) if d.get("eta") is not None else None
    d["has_coordinates"] = d.get("latitude") is not None and d.get("longitude") is not None
    return d


def list_orders(conn, date=None, date_to=None, status=None, shift_id=None, search=None, limit=2000):
    where, params = [], []
    if date and date_to:
        where.append("o.delivery_date BETWEEN ? AND ?")
        params += [date, date_to]
    elif date:
        where.append("o.delivery_date = ?")
        params.append(date)
    if status:
        statuses = [s for s in str(status).split(",") if s in ORDER_STATUSES]
        if statuses:
            where.append(f"o.status IN ({', '.join('?' for _ in statuses)})")
            params += statuses
    if shift_id not in (None, ""):
        where.append("(o.shift_id = ? OR o.shift_id IS NULL)")
        params.append(int(shift_id))
    if search:
        where.append("(o.order_number LIKE ? OR o.customer_name LIKE ? OR o.address LIKE ?)")
        params += [f"%{search}%"] * 3
    sql = ORDER_SELECT + (" WHERE " + " AND ".join(where) if where else "")
    sql += " ORDER BY o.delivery_date ASC, o.order_number ASC LIMIT ?"
    params.append(int(limit))
    return [serialize_order(r) for r in conn.execute(sql, params).fetchall()]


def get_order(conn, order_number):
    row = conn.execute(ORDER_SELECT + " WHERE o.order_number = ?", (order_number,)).fetchone()
    return serialize_order(row) if row else None


def patch_order(conn, order_number, payload):
    """Atualiza campos e/ou status (ex.: baixa de entrega: delivered/failed)."""
    row = conn.execute("SELECT id, status FROM orders WHERE order_number = ?", (order_number,)).fetchone()
    if not row:
        return None
    payload = dict(payload or {})
    new_status = payload.pop("status", None)
    if "order_number" in canonicalize_keys(payload):
        raise ValidationError("o número do pedido não pode ser alterado.")
    clean = normalize_order(conn, payload, partial=True)
    clean.pop("order_number", None)

    if clean and row["status"] not in UPSERT_ALLOWED_STATUSES:
        raise ValidationError(
            f"pedido já está '{ORDER_STATUSES[row['status']]}'; desfaça o plano antes de alterar dados de entrega."
        )
    if new_status is not None and new_status not in ORDER_STATUSES:
        raise ValidationError(f"status inválido. Use: {', '.join(ORDER_STATUSES)}.")

    sets, params = [], []
    for k, v in clean.items():
        sets.append(f"{k} = ?")
        params.append(v)
    if new_status is not None:
        sets.append("status = ?")
        params.append(new_status)
        if new_status == "pending":
            sets.append("plan_id = NULL")
    if sets:
        conn.execute(
            f"UPDATE orders SET {', '.join(sets)}, updated_at = CURRENT_TIMESTAMP WHERE id = ?", params + [row["id"]]
        )
        if new_status == "pending":
            conn.execute("DELETE FROM plan_stops WHERE order_id = ?", (row["id"],))
    return get_order(conn, order_number)


def delete_order(conn, order_number, hard=False):
    """Cancela o pedido (padrão). hard=True remove definitivamente pedidos ainda órfãos/cancelados."""
    row = conn.execute("SELECT id, status FROM orders WHERE order_number = ?", (order_number,)).fetchone()
    if not row:
        return None
    if hard:
        if row["status"] not in ("pending", "cancelled", "failed"):
            raise ValidationError("só é possível excluir pedidos órfãos, cancelados ou com falha.")
        conn.execute("UPDATE locations SET order_id = NULL WHERE order_id = ?", (row["id"],))
        conn.execute("DELETE FROM orders WHERE id = ?", (row["id"],))
        return {"deleted": order_number}
    if row["status"] == "delivered":
        raise ValidationError("pedido já entregue não pode ser cancelado.")
    conn.execute("UPDATE orders SET status = 'cancelled', updated_at = CURRENT_TIMESTAMP WHERE id = ?", (row["id"],))
    return get_order(conn, order_number)


def orders_summary(conn, date):
    rows = conn.execute(
        "SELECT status, COUNT(*) AS n FROM orders WHERE delivery_date = ? GROUP BY status", (date,)
    ).fetchall()
    out = {k: 0 for k in ORDER_STATUSES}
    out.update({r["status"]: r["n"] for r in rows})
    out["overdue_pending"] = conn.execute(
        "SELECT COUNT(*) FROM orders WHERE status = 'pending' AND delivery_date < ?", (date,)
    ).fetchone()[0]
    return out


# ============================================================
# Importação de planilhas (Excel / CSV)
# ============================================================
def read_tabular_file(filename, content):
    """Lê .xlsx/.xlsm ou .csv e devolve lista de dicionários (cabeçalho na primeira linha não vazia)."""
    name = (filename or "").lower()
    if name.endswith((".xlsx", ".xlsm")):
        try:
            from openpyxl import load_workbook
        except ImportError:
            raise ValidationError("Biblioteca 'openpyxl' não instalada. Execute: pip install -r requirements.txt")
        try:
            wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        except Exception as exc:
            raise ValidationError(f"Arquivo Excel inválido: {exc}")
        ws = wb["Pedidos"] if "Pedidos" in wb.sheetnames else wb.worksheets[0]
        raw_rows = [list(r) for r in ws.iter_rows(values_only=True)]
        wb.close()
    elif name.endswith((".csv", ".txt")):
        text = None
        for enc in ("utf-8-sig", "cp1252", "latin-1"):
            try:
                text = content.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        sample = text[:4096]
        delimiter = ";" if sample.count(";") >= sample.count(",") else ","
        raw_rows = list(csv.reader(io.StringIO(text), delimiter=delimiter))
    elif name.endswith(".xls"):
        raise ValidationError("Formato .xls (Excel 97-2003) não suportado. Salve como .xlsx ou .csv.")
    else:
        raise ValidationError("Envie um arquivo .xlsx ou .csv.")

    header_idx = next((i for i, r in enumerate(raw_rows) if any(not is_blank(c) for c in r)), None)
    if header_idx is None:
        raise ValidationError("A planilha está vazia.")
    header = ["" if c is None else str(c) for c in raw_rows[header_idx]]
    mapped = {normalize_key(h) for h in header if _ALIAS_LOOKUP.get(normalize_key(h))}
    if not any(_ALIAS_LOOKUP[k] == "order_number" for k in mapped):
        raise ValidationError(
            "Coluna do número do pedido não encontrada. Use o cabeçalho 'pedido' (veja o modelo para download)."
        )

    rows = []
    for r in raw_rows[header_idx + 1:]:
        if not any(not is_blank(c) for c in r):
            continue
        rows.append({header[i]: r[i] for i in range(min(len(header), len(r))) if header[i]})
    return rows, header_idx + 2  # linha (1-based) do primeiro registro


def import_orders_file(conn, filename, content, default_date=None):
    rows, first_line = read_tabular_file(filename, content)
    result = upsert_orders(conn, rows, source="excel", default_date=default_date)
    for err in result["errors"]:
        err["line"] = err.pop("row") + first_line - 1  # converte para a linha real da planilha
    result["rows_read"] = len(rows)
    return result


def build_orders_template():
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    wb = Workbook()
    ws = wb.active
    ws.title = "Pedidos"
    ws.append([c[0] for c in TEMPLATE_COLUMNS])
    today = dt.date.today()
    ws.append([today if c[0] == "data_entrega" else c[2] for c in TEMPLATE_COLUMNS])
    ex2 = ["PED-1002", "Farmácia Saúde", "Rua dos Andradas, 500, Porto Alegre, RS", None, None, today, "Tarde",
           None, None, 8, 5, 0, 80.0, "não", "", ""]
    ws.append(ex2)
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="0F172A")
    for col_idx, col in enumerate(TEMPLATE_COLUMNS, start=1):
        ws.column_dimensions[ws.cell(row=1, column=col_idx).column_letter].width = max(12, len(col[0]) + 4)
        if col[0] == "data_entrega":
            for row in (2, 3):
                ws.cell(row=row, column=col_idx).number_format = "DD/MM/YYYY"
    ws.column_dimensions["C"].width = 42
    ws.freeze_panes = "A2"

    help_ws = wb.create_sheet("Instruções")
    help_ws.append(["Coluna", "Descrição"])
    for c in TEMPLATE_COLUMNS:
        help_ws.append([c[0], c[1]])
    help_ws.append([])
    help_ws.append(["Regras", "Pedidos com o mesmo número são atualizados enquanto estiverem órfãos ou com falha."])
    help_ws.append(["", "Pedidos já roteirizados, entregues ou cancelados não são alterados por reenvio."])
    help_ws.append(["", "Também são aceitas as colunas rua, numero, bairro, cidade, uf e cep no lugar de 'endereco'."])
    help_ws.column_dimensions["A"].width = 18
    help_ws.column_dimensions["B"].width = 90
    for cell in help_ws[1]:
        cell.font = Font(bold=True)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ============================================================
# Frota cadastrada (placas + motoristas) aplicada ao solver
# ============================================================
def get_shift(conn, shift_id):
    if shift_id in (None, ""):
        return None
    row = conn.execute("SELECT * FROM shifts WHERE id = ?", (int(shift_id),)).fetchone()
    return dict(row) if row else None


def shift_window(shift):
    """Retorna (início, fim) em minutos; turnos que cruzam a meia-noite terminam após 1440."""
    start, end = int(shift["start_time"]), int(shift["end_time"])
    if end <= start:
        end += 1440
    return start, end


def list_fleet_units(conn):
    return [
        dict(r)
        for r in conn.execute(
            """SELECT v.*, d.name AS driver_name, vt.name AS vehicle_type_name, s.name AS shift_name
               FROM vehicles v
               LEFT JOIN drivers d ON d.id = v.driver_id
               LEFT JOIN vehicle_types vt ON vt.id = v.vehicle_type_id
               LEFT JOIN shifts s ON s.id = v.shift_id
               ORDER BY v.plate"""
        ).fetchall()
    ]


_FROM_SETTINGS = object()


def apply_fleet(conn, vehicle_types, settings, shift=_FROM_SETTINGS):
    """
    Converte os tipos de veículo na frota efetiva para o solver:
      - Tipos com placas cadastradas usam uma instância por placa ativa e disponível no turno
        (num_vehicles passa a ser a quantidade de placas). Tipos sem placas usam num_vehicles.
      - Com um turno de planejamento ativo, o início da jornada e o limite de jornada respeitam o turno.
    """
    units = list_fleet_units(conn)
    if shift is _FROM_SETTINGS:
        shift = get_shift(conn, settings.get("planning_shift_id"))
    effective = []
    for vt in vehicle_types:
        vt = dict(vt)
        registered = [u for u in units if u["vehicle_type_id"] == vt["id"]]
        if registered:
            available = [
                u for u in registered
                if u["active"] and (shift is None or u["shift_id"] is None or u["shift_id"] == shift["id"])
            ]
            vt["units"] = [{"id": u["id"], "plate": u["plate"], "driver_name": u["driver_name"] or ""} for u in available]
            vt["num_vehicles"] = len(available)
        if shift:
            start, end = shift_window(shift)
            vt["work_start_time"] = start
            vt["working_time_limit"] = min(int(vt["working_time_limit"]), end - start)
        effective.append(vt)
    return effective


# ============================================================
# Carga dos pedidos órfãos na planilha de locais (pré-roteirização)
# ============================================================
def eligible_orders(conn, date, shift, include_overdue=True, order_numbers=None):
    """Pedidos órfãos que entram na roteirização da data/turno (sem turno = qualquer turno)."""
    where = ["status = 'pending'", "(delivery_date = ? OR (? AND delivery_date < ?))"]
    params = [date, 1 if include_overdue else 0, date]
    if shift:
        where.append("(shift_id IS NULL OR shift_id = ?)")
        params.append(shift["id"])
    if order_numbers:
        where.append(f"order_number IN ({', '.join('?' for _ in order_numbers)})")
        params += list(order_numbers)
    return [dict(r) for r in conn.execute(
        f"SELECT * FROM orders WHERE {' AND '.join(where)} ORDER BY delivery_date, order_number", params
    ).fetchall()]


def routing_preview(conn, date, shift_id=None, include_overdue=True):
    """
    Conferência antes de roteirizar: pedidos elegíveis, pendências de endereço, frota disponível
    no turno, capacidade e conflitos de horário do depósito. 'blockers' impedem a roteirização.
    """
    date = parse_date(date, "data")
    if not date:
        raise ValidationError("Informe a data da operação.")
    shift = get_shift(conn, shift_id)
    settings = get_settings(conn)
    orders = eligible_orders(conn, date, shift, include_overdue)

    no_coords = [o for o in orders if o["latitude"] is None or o["longitude"] is None]
    no_address = [o["order_number"] for o in no_coords if not (o["address"] or "").strip()]
    total_load = sum(float(o["delivery_amount"]) for o in orders)
    max_order = max((float(o["delivery_amount"]) for o in orders), default=0.0)

    raw_vts = [dict(r) for r in conn.execute("SELECT * FROM vehicle_types ORDER BY id").fetchall()]
    vts = apply_fleet(conn, raw_vts, settings, shift=shift)
    depots = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM locations WHERE is_depot = 1").fetchall()}
    default_depot = min(depots) if depots else None

    fleet, used_depots = [], set()
    for vt in vts:
        count = int(vt["num_vehicles"])
        if count <= 0:
            continue
        depot_id = vt["start_depot_id"] or default_depot
        used_depots.add(depot_id)
        used_depots.add(vt["return_depot_id"] or depot_id)
        fleet.append({
            "vehicle_type": vt["name"], "capacity": float(vt["capacity"]), "count": count,
            "registered": vt.get("units") is not None,
            "units": vt.get("units") or [],
            "depot": depots.get(depot_id, {}).get("name"),
        })
    vehicles = sum(f["count"] for f in fleet)
    capacity_per_round = sum(f["capacity"] * f["count"] for f in fleet)
    max_capacity = max((f["capacity"] for f in fleet), default=0.0)

    blockers, warnings = [], []
    if not depots:
        blockers.append("Nenhum depósito cadastrado (Cadastros → Depósitos).")
    if not vehicles:
        blockers.append("Nenhum veículo disponível neste turno (Cadastros → Veículos).")
    if not orders:
        blockers.append("Não há pedidos órfãos para esta data/turno.")
    if no_address:
        warnings.append(f"{len(no_address)} pedido(s) sem endereço nem coordenadas ficarão órfãos: "
                        + ", ".join(no_address[:10]) + ("..." if len(no_address) > 10 else ""))
    if max_order > max_capacity > 0:
        big = [o["order_number"] for o in orders if float(o["delivery_amount"]) > max_capacity]
        warnings.append(f"{len(big)} pedido(s) excedem a capacidade do maior veículo ({max_capacity:g}): "
                        + ", ".join(big[:10]))
    if shift:
        start, end = shift_window(shift)
        for d_id in sorted(x for x in used_depots if x in depots):
            d = depots[d_id]
            if d["tw_start"] > start:
                warnings.append(f"O depósito '{d['name']}' abre às {format_minutes(d['tw_start'])}, depois do início do "
                                f"turno ({format_minutes(start)}): os veículos só saem a partir desse horário.")
            if d["tw_end"] < end:
                warnings.append(f"O depósito '{d['name']}' fecha às {format_minutes(d['tw_end'])}, antes do fim do turno "
                                f"({format_minutes(end)}): todas as viagens precisam voltar até esse horário.")
            if d["tw_end"] <= start:
                blockers.append(f"O depósito '{d['name']}' já está fechado durante o turno "
                                f"({format_minutes(d['tw_start'])}–{format_minutes(d['tw_end'])}).")

    manual_customers = conn.execute(
        "SELECT COUNT(*) FROM locations WHERE is_depot = 0 AND order_id IS NULL"
    ).fetchone()[0]
    plans = conn.execute(
        "SELECT COUNT(*) FROM route_plans WHERE plan_date = ? AND COALESCE(shift_id, 0) = ?",
        (date, shift["id"] if shift else 0),
    ).fetchone()[0]
    return {
        "date": date,
        "shift": shift,
        "orders": len(orders),
        "orders_today": sum(1 for o in orders if o["delivery_date"] == date),
        "orders_overdue": sum(1 for o in orders if o["delivery_date"] < date),
        "to_geocode": len(no_coords) - len(no_address),
        "without_address": len(no_address),
        "total_load": round(total_load, 2),
        "vehicles": vehicles,
        "capacity_per_round": round(capacity_per_round, 2),
        "rounds_needed": round(total_load / capacity_per_round, 1) if capacity_per_round else None,
        "fleet": fleet,
        "manual_customers": manual_customers,
        "existing_plans": plans,
        "blockers": blockers,
        "warnings": warnings,
    }


def load_orders_for_routing(conn, date, shift_id=None, include_overdue=True, replace_customers=True,
                            multi_trip=True, geocode=True, order_numbers=None):
    date = parse_date(date, "data")
    if not date:
        raise ValidationError("Informe a data da operação.")
    shift = get_shift(conn, shift_id)
    if shift_id not in (None, "") and not shift:
        raise ValidationError("Turno não encontrado.")
    if not conn.execute("SELECT COUNT(*) FROM locations WHERE is_depot = 1").fetchone()[0]:
        raise ValidationError("Cadastre ao menos um depósito na aba 1. Locais antes de roteirizar.")

    orders = eligible_orders(conn, date, shift, include_overdue, order_numbers)

    warnings, skipped = [], []
    ready = []
    geocoded = 0
    for o in orders:
        if o["latitude"] is None or o["longitude"] is None:
            coords = None
            if geocode and o["address"]:
                try:
                    coords = geocode_address(o["address"])
                except Exception as exc:
                    warnings.append(f"{o['order_number']}: erro ao geocodificar ({exc}).")
                if coords:
                    o["latitude"], o["longitude"] = round(coords[0], 6), round(coords[1], 6)
                    conn.execute(
                        "UPDATE orders SET latitude = ?, longitude = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                        (o["latitude"], o["longitude"], o["id"]),
                    )
                    geocoded += 1
                    time.sleep(1.0)  # política de uso do Nominatim
            if o["latitude"] is None or o["longitude"] is None:
                skipped.append(o["order_number"])
                continue
        ready.append(o)
    if skipped:
        warnings.append(
            f"{len(skipped)} pedido(s) sem coordenadas ficaram órfãos: {', '.join(skipped[:20])}"
            + ("..." if len(skipped) > 20 else "")
        )

    if replace_customers:
        conn.execute("DELETE FROM locations WHERE is_depot = 0")
    else:
        conn.execute("DELETE FROM locations WHERE is_depot = 0 AND order_id IS NOT NULL")

    if shift:
        sh_start, sh_end = shift_window(shift)
    else:
        sh_start, sh_end = 0, 1439
    for o in ready:
        tw_start = o["tw_start"] if o["tw_start"] is not None else sh_start
        tw_end = o["tw_end"] if o["tw_end"] is not None else sh_end
        if shift and sh_end > 1440 and tw_end < sh_start:  # janela após a meia-noite em turno noturno
            tw_start, tw_end = tw_start + 1440, tw_end + 1440
        label = o["order_number"] + (f" · {o['customer_name']}" if o["customer_name"] else "")
        conn.execute(
            """INSERT INTO locations
               (name, address, latitude, longitude, is_depot, tw_start, tw_end, service_time,
                pickup_amount, delivery_amount, profit, must_visit, order_id)
               VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (label, o["address"], o["latitude"], o["longitude"], tw_start, tw_end, o["service_time"],
             o["pickup_amount"], o["delivery_amount"], o["value"], o["must_visit"], o["id"]),
        )
    sync_compatibility(conn)

    settings_upd = {
        "planning_date": date,
        "planning_shift_id": str(shift["id"]) if shift else "",
        "planning_solution_floor": str(conn.execute("SELECT COALESCE(MAX(id), 0) FROM solutions").fetchone()[0]),
        "data_dirty": "1",
    }
    if multi_trip:
        settings_upd["return_to_depot"] = MULTI_TRIP_MODE
    update_settings(settings_upd, conn)

    settings = get_settings(conn)
    locations = [dict(r) for r in conn.execute("SELECT * FROM locations ORDER BY is_depot DESC, id ASC").fetchall()]
    rows, dist_warnings = populate_distance_matrix(locations, settings)
    conn.execute("DELETE FROM distances")
    conn.executemany("INSERT INTO distances (origin_id, dest_id, distance, duration) VALUES (?, ?, ?, ?)", rows)
    update_settings({"distances_dirty": "0"}, conn)

    total_load = sum(float(o["delivery_amount"]) for o in ready)
    return {
        "date": date,
        "shift": shift["name"] if shift else None,
        "loaded": len(ready),
        "skipped_without_coordinates": skipped,
        "geocoded": geocoded,
        "total_delivery_amount": round(total_load, 2),
        "warnings": warnings + dist_warnings[:5],
    }


# ============================================================
# Planos de rota (confirmação da roteirização)
# ============================================================
def _split_trips(stops):
    """Percorre as paradas e numera as viagens (cada retorno ao depósito encerra uma viagem)."""
    trip, seq = 1, 0
    for i, s in enumerate(stops):
        if s["is_depot"]:
            if i > 0 and seq > 0:
                trip += 1
                seq = 0
            continue
        seq += 1
        yield trip, seq, s


def commit_plan(conn):
    settings = get_settings(conn)
    date = settings.get("planning_date")
    if not date:
        raise ValidationError("Nenhum lote de pedidos carregado. Carregue os pedidos do dia/turno antes de confirmar.")
    latest = get_latest_solution(conn)
    floor = int(settings.get("planning_solution_floor") or 0)
    if not latest or latest["id"] <= floor:
        raise ValidationError("Execute o solver após carregar os pedidos para gerar as rotas a confirmar.")

    loc_orders = {
        r["id"]: r["order_id"]
        for r in conn.execute("SELECT id, order_id FROM locations WHERE order_id IS NOT NULL").fetchall()
    }
    shift = get_shift(conn, settings.get("planning_shift_id"))
    stops_to_insert, routed_ids, skipped = [], set(), []
    vehicles_used, trips = set(), 0
    total_distance = total_cost = 0.0

    for route in latest["data"]["routes"]:
        route_has_orders = False
        route_trips = set()
        for trip, seq, s in _split_trips(route.get("stops", [])):
            order_id = loc_orders.get(s["location_id"])
            if order_id is None:
                continue
            status = conn.execute("SELECT status, order_number FROM orders WHERE id = ?", (order_id,)).fetchone()
            if not status or status["status"] != "pending" or order_id in routed_ids:
                if status:
                    skipped.append(status["order_number"])
                continue
            routed_ids.add(order_id)
            route_has_orders = True
            route_trips.add(trip)
            stops_to_insert.append((order_id, route.get("vehicle_id"), route["vehicle_label"], route.get("plate") or "",
                                    route.get("driver_name") or "", trip, seq, s["arrival_time"], s["departure_time"]))
        if route_has_orders:
            vehicles_used.add(route["vehicle_label"])
            trips += len(route_trips)
            total_distance += float(route.get("distance", 0))
            total_cost += float(route.get("cost", 0))

    if not stops_to_insert:
        raise ValidationError("A solução atual não contém pedidos órfãos para confirmar.")

    cur = conn.execute(
        """INSERT INTO route_plans (plan_date, shift_id, shift_name, solution_id, orders_routed, vehicles_used,
                                    trips, total_distance, total_cost)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (date, shift["id"] if shift else None, shift["name"] if shift else "", latest["id"], len(stops_to_insert),
         len(vehicles_used), trips, round(total_distance, 2), round(total_cost, 2)),
    )
    plan_id = cur.lastrowid
    conn.executemany(
        """INSERT INTO plan_stops (plan_id, order_id, vehicle_id, vehicle_label, plate, driver_name,
                                   trip_number, stop_sequence, arrival_time, departure_time)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        [(plan_id,) + row for row in stops_to_insert],
    )
    ids = list(routed_ids)
    marks = ", ".join("?" for _ in ids)
    conn.execute(
        f"UPDATE orders SET status = 'routed', plan_id = ?, updated_at = CURRENT_TIMESTAMP WHERE id IN ({marks})",
        [plan_id] + ids,
    )
    # Evita que uma nova execução do solver roteirize novamente os pedidos já confirmados
    conn.execute(f"UPDATE locations SET must_visit = 'Don''t visit' WHERE order_id IN ({marks})", ids)
    update_settings({"planning_solution_floor": str(latest["id"]), "data_dirty": "1"}, conn)

    orphans = [
        r["order_number"] for r in conn.execute(
            """SELECT o.order_number FROM locations l JOIN orders o ON o.id = l.order_id
               WHERE o.status = 'pending' ORDER BY o.order_number"""
        ).fetchall()
    ]
    return {"plan": get_plan(conn, plan_id), "orphans": orphans, "skipped": skipped}


def _pending_solution(conn, settings):
    latest = get_latest_solution(conn)
    floor = int(settings.get("planning_solution_floor") or 0)
    if not settings.get("planning_date") or not latest or latest["id"] <= floor:
        return None
    return latest


def routing_review(conn):
    """Resultado da última roteirização ainda não confirmada, organizado por veículo e viagem."""
    settings = get_settings(conn)
    shift = get_shift(conn, settings.get("planning_shift_id"))
    base = {"planning_date": settings.get("planning_date") or None, "shift": shift}
    latest = _pending_solution(conn, settings)
    if not latest:
        return {**base, "pending": False}

    loaded = {
        r["location_id"]: dict(r)
        for r in conn.execute(
            """SELECT l.id AS location_id, o.id, o.order_number, o.customer_name, o.address, o.delivery_amount,
                      o.pickup_amount, o.must_visit, o.status, o.tw_start, o.tw_end
               FROM locations l JOIN orders o ON o.id = l.order_id"""
        ).fetchall()
    }
    data = latest["data"]
    vehicles, routed = [], set()
    for route in data["routes"]:
        trips = {}
        for trip, seq, s in _split_trips(route.get("stops", [])):
            o = loaded.get(s["location_id"])
            if not o or o["status"] != "pending":
                continue
            routed.add(o["id"])
            trips.setdefault(trip, []).append({
                "sequence": seq, "order_number": o["order_number"], "customer_name": o["customer_name"],
                "address": o["address"], "delivery_amount": o["delivery_amount"], "eta": s["arrival_str"],
                "departure": s["departure_str"], "lat": s["lat"], "lng": s["lng"],
            })
        if not trips:
            continue
        vehicles.append({
            "vehicle_label": route["vehicle_label"], "plate": route.get("plate") or "",
            "driver_name": route.get("driver_name") or "", "vehicle_type": route.get("vehicle_type_name"),
            "capacity": route.get("capacity"), "distance": route.get("distance"), "cost": route.get("cost"),
            "start": route["stops"][0]["departure_str"] if route.get("stops") else None,
            "end": route["stops"][-1]["arrival_str"] if route.get("stops") else None,
            "path": [[s["lat"], s["lng"]] for s in route.get("stops", [])],
            "trips": [
                {"trip_number": n, "stops": stops, "load": round(sum(x["delivery_amount"] for x in stops), 2)}
                for n, stops in sorted(trips.items())
            ],
        })

    orphans = []
    for o in loaded.values():
        if o["status"] != "pending" or o["id"] in routed:
            continue
        reason = ("Opcional: não compensou incluir" if o["must_visit"] == "May be visited"
                  else "Sem veículo com capacidade/horário disponível")
        orphans.append({"order_number": o["order_number"], "customer_name": o["customer_name"],
                        "delivery_amount": o["delivery_amount"], "reason": reason})
    orphans.sort(key=lambda x: x["order_number"])
    depots = [{"name": r["name"], "lat": r["latitude"], "lng": r["longitude"]}
              for r in conn.execute("SELECT * FROM locations WHERE is_depot = 1").fetchall()]
    return {
        **base,
        "pending": True,
        "solution_id": latest["id"],
        "objective_label": data.get("objective_label"),
        "orders_routed": len(routed),
        "orphans": orphans,
        "vehicles": vehicles,
        "vehicles_used": len(vehicles),
        "trips": sum(len(v["trips"]) for v in vehicles),
        "total_distance": round(sum(v["distance"] or 0 for v in vehicles), 2),
        "total_cost": round(sum(v["cost"] or 0 for v in vehicles), 2),
        "depots": depots,
        # Pedidos não atendidos já aparecem em 'orphans'; aqui ficam apenas outros alertas
        "warnings": [i for i in data.get("issues", []) if "(visitas atuais: 0)" not in i],
    }


def discard_routing(conn):
    """Descarta o resultado não confirmado: os pedidos continuam órfãos."""
    latest = conn.execute("SELECT COALESCE(MAX(id), 0) FROM solutions").fetchone()[0]
    update_settings({"planning_solution_floor": str(latest)}, conn)
    return {"status": "discarded"}


def list_plans(conn, date=None, limit=50):
    sql = "SELECT * FROM route_plans"
    params = []
    if date:
        sql += " WHERE plan_date = ?"
        params.append(date)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(int(limit))
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def get_plan(conn, plan_id):
    plan = conn.execute("SELECT * FROM route_plans WHERE id = ?", (plan_id,)).fetchone()
    if not plan:
        return None
    plan = dict(plan)
    rows = conn.execute(
        """SELECT ps.*, o.order_number, o.customer_name, o.address, o.latitude, o.longitude, o.phone, o.notes,
                  o.delivery_amount, o.pickup_amount, o.value, o.status
           FROM plan_stops ps JOIN orders o ON o.id = ps.order_id
           WHERE ps.plan_id = ?
           ORDER BY ps.vehicle_label, ps.trip_number, ps.stop_sequence""",
        (plan_id,),
    ).fetchall()
    vehicles = {}
    for r in rows:
        r = dict(r)
        r["eta_str"] = format_minutes(r["arrival_time"]) if r["arrival_time"] is not None else None
        r["departure_str"] = format_minutes(r["departure_time"]) if r["departure_time"] is not None else None
        v = vehicles.setdefault(r["vehicle_label"], {
            "vehicle_label": r["vehicle_label"], "vehicle_id": r["vehicle_id"], "plate": r["plate"],
            "driver_name": r["driver_name"], "trips": {},
        })
        v["trips"].setdefault(r["trip_number"], []).append(r)
    plan["vehicles"] = [
        {**v, "trips": [{"trip_number": t, "stops": stops, "load": round(sum(s["delivery_amount"] for s in stops), 2)}
                        for t, stops in sorted(v["trips"].items())]}
        for v in vehicles.values()
    ]
    return plan


def undo_plan(conn, plan_id):
    """Desfaz um plano: pedidos ainda 'routed' voltam a ser órfãos."""
    plan = conn.execute("SELECT id FROM route_plans WHERE id = ?", (plan_id,)).fetchone()
    if not plan:
        return None
    ids = [r["id"] for r in conn.execute(
        "SELECT id FROM orders WHERE plan_id = ? AND status = 'routed'", (plan_id,)
    ).fetchall()]
    if ids:
        marks = ", ".join("?" for _ in ids)
        conn.execute(
            f"UPDATE orders SET status = 'pending', plan_id = NULL, updated_at = CURRENT_TIMESTAMP WHERE id IN ({marks})",
            ids,
        )
        conn.execute(
            f"""UPDATE locations SET must_visit = (SELECT must_visit FROM orders WHERE orders.id = locations.order_id)
                WHERE order_id IN ({marks})""",
            ids,
        )
    conn.execute("UPDATE orders SET plan_id = NULL WHERE plan_id = ?", (plan_id,))
    conn.execute("DELETE FROM route_plans WHERE id = ?", (plan_id,))
    update_settings({"data_dirty": "1"}, conn)
    return {"released_orders": len(ids)}


def export_plan_xlsx(conn, plan_id):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    plan = get_plan(conn, plan_id)
    if not plan:
        return None, None
    wb = Workbook()
    ws = wb.active
    ws.title = "Rotas"
    header = ["Placa", "Motorista", "Veículo", "Viagem", "Seq.", "Pedido", "Cliente", "Endereço", "Chegada",
              "Saída", "Entrega", "Coleta", "Valor", "Telefone", "Observações", "Status"]
    ws.append(header)
    for v in plan["vehicles"]:
        for t in v["trips"]:
            for s in t["stops"]:
                ws.append([v["plate"], v["driver_name"], v["vehicle_label"], t["trip_number"], s["stop_sequence"],
                           s["order_number"], s["customer_name"], s["address"], s["eta_str"], s["departure_str"],
                           s["delivery_amount"], s["pickup_amount"], s["value"], s["phone"], s["notes"],
                           ORDER_STATUSES.get(s["status"], s["status"])])
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="0F172A")
    widths = [10, 18, 24, 7, 6, 12, 26, 44, 8, 8, 8, 8, 10, 16, 28, 14]
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[ws.cell(row=1, column=i).column_letter].width = w
    ws.freeze_panes = "A2"

    summary = wb.create_sheet("Resumo")
    for row in (
        ("Plano", plan["id"]), ("Data", plan["plan_date"]), ("Turno", plan["shift_name"] or "-"),
        ("Pedidos roteirizados", plan["orders_routed"]), ("Veículos", plan["vehicles_used"]),
        ("Viagens", plan["trips"]), ("Distância total", plan["total_distance"]), ("Custo total", plan["total_cost"]),
    ):
        summary.append(row)
    summary.column_dimensions["A"].width = 22

    buf = io.BytesIO()
    wb.save(buf)
    shift_part = f"_{normalize_key(plan['shift_name'])}" if plan["shift_name"] else ""
    return buf.getvalue(), f"plano_{plan['id']}_{plan['plan_date']}{shift_part}.xlsx"
