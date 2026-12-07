"""Regra de acesso: compara uma placa lida com a lista de placas autorizadas/bloqueadas."""
import csv
import io
from datetime import date, datetime, timezone

from .models import AuthorizedPlate, Camera, PlateEvent
from .vision.plates import canonical_plate, clean, plate_format

ALERT_STATUSES = {"not_authorized", "blocked", "expired"}
ACCESS_LABELS = {"authorized": "Autorizada", "not_authorized": "Não autorizada", "blocked": "Bloqueada",
                 "expired": "Fora da validade", "unknown": "Leitura incompleta"}


def local_date(when: datetime) -> date:
    """Datas de validade são do calendário local do servidor, não UTC."""
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone().date()


def check_access(db, plate: str, when: datetime) -> tuple[str, AuthorizedPlate | None]:
    if plate_format(plate) == "invalida":
        return "unknown", None
    entry = (db.query(AuthorizedPlate)
             .filter(AuthorizedPlate.canonical == canonical_plate(plate), AuthorizedPlate.active.is_(True))
             .first())
    if entry is None:
        return "not_authorized", None
    if entry.kind == "blocked":
        return "blocked", entry
    day = local_date(when)
    if (entry.valid_from and day < entry.valid_from) or (entry.valid_until and day > entry.valid_until):
        return "expired", entry
    return "authorized", entry


def apply_access(db, event: PlateEvent, camera: Camera | None = None) -> None:
    """Preenche situação de acesso e alerta de uma leitura. Chamado ao criar e ao revisar."""
    if event.status == "false_positive":
        event.access_status, event.authorized_id, event.alert = "unknown", None, False
        return
    plate = event.corrected_text or event.plate
    status, entry = check_access(db, plate, event.created_at)
    event.access_status = status
    event.authorized_id = entry.id if entry else None
    if camera is None:
        camera = db.get(Camera, event.camera_id)
    wants_alert = bool(camera and camera.alert_unauthorized)
    was_alert = event.alert
    event.alert = wants_alert and status in ALERT_STATUSES
    if event.alert and not was_alert:
        event.alert_ack = False


# ---------------- CSV ----------------
CSV_HEADER = ["placa", "tipo", "responsavel", "unidade", "valido_de", "valido_ate", "ativa", "observacao"]
KIND_IN = {"liberada": "allowed", "autorizada": "allowed", "allowed": "allowed", "": "allowed",
           "bloqueada": "blocked", "blocked": "blocked"}


def parse_date(value: str) -> date | None:
    value = (value or "").strip()
    if not value:
        return None
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            pass
    raise ValueError(f"data inválida: {value}")


def parse_bool(value: str) -> bool:
    return (value or "sim").strip().lower() not in {"nao", "não", "n", "0", "false", "inativa", "no"}


def import_csv(db, text: str) -> dict:
    """Importa/atualiza a lista. Aceita ; ou , como separador e cabeçalho opcional."""
    text = text.lstrip("\ufeff")
    sample = text[:2000]
    delimiter = ";" if sample.count(";") >= sample.count(",") else ","
    rows = list(csv.reader(io.StringIO(text), delimiter=delimiter))
    if rows and clean(rows[0][0] if rows[0] else "") in {"PLACA", "PLATE"}:
        header = [h.strip().lower() for h in rows[0]]
        rows = rows[1:]
    else:
        header = CSV_HEADER
    index = {name: header.index(name) for name in CSV_HEADER if name in header}
    added = updated = 0
    errors = []
    for line_no, row in enumerate(rows, start=2 if header is not CSV_HEADER else 1):
        if not any(cell.strip() for cell in row):
            continue
        get = lambda key: row[index[key]].strip() if key in index and index[key] < len(row) else ""
        plate = clean(get("placa"))
        try:
            if plate_format(plate) == "invalida":
                raise ValueError(f"placa fora do padrão: {get('placa') or '(vazia)'}")
            kind = KIND_IN.get(get("tipo").lower())
            if kind is None:
                raise ValueError(f"tipo deve ser liberada ou bloqueada: {get('tipo')}")
            data = dict(plate=plate, canonical=canonical_plate(plate), kind=kind,
                        owner=get("responsavel")[:120], unit=get("unidade")[:120],
                        valid_from=parse_date(get("valido_de")), valid_until=parse_date(get("valido_ate")),
                        active=parse_bool(get("ativa")), notes=get("observacao")[:1000])
        except ValueError as exc:
            errors.append(f"linha {line_no}: {exc}")
            continue
        entry = db.query(AuthorizedPlate).filter(AuthorizedPlate.canonical == data["canonical"]).first()
        if entry:
            for key, value in data.items():
                setattr(entry, key, value)
            updated += 1
        else:
            db.add(AuthorizedPlate(**data))
            db.flush()
            added += 1
    return {"added": added, "updated": updated, "errors": errors[:50], "error_count": len(errors)}


def export_csv(entries) -> str:
    out = io.StringIO()
    writer = csv.writer(out, delimiter=";")
    writer.writerow(CSV_HEADER)
    for e in entries:
        writer.writerow([e.plate, "bloqueada" if e.kind == "blocked" else "liberada", e.owner, e.unit,
                         e.valid_from.strftime("%d/%m/%Y") if e.valid_from else "",
                         e.valid_until.strftime("%d/%m/%Y") if e.valid_until else "",
                         "sim" if e.active else "não", e.notes])
    return "\ufeff" + out.getvalue()  # BOM: o Excel abre com acentos corretos
