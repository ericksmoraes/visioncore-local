"""API pública do VisionCore (v1).

Autenticação: cabeçalho "X-API-Key: <chave>" ou "Authorization: Bearer <chave>".
Chaves são criadas na tela Integrações. A URL de acionamento de sensor usa o token do próprio
sensor no caminho (para dispositivos simples que só fazem GET), sem chave de API.
Documentação interativa: /api/v1/docs
"""
from datetime import datetime, timezone
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Security
from fastapi.responses import Response
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .access import ACCESS_LABELS, apply_access
from .database import get_db
from .integrations import check_api_key, fire_sensor
from .models import AuthorizedPlate, Camera, PlateEvent, Sensor
from .vision.plates import canonical_plate, clean, display_plate, plate_format

api = FastAPI(
    title="VisionCore API", version="1.0",
    description="Leituras de placas, alertas, lista de acesso e sensores. "
                "Autentique com o cabeçalho **X-API-Key** (chave criada na tela Integrações).",
    docs_url="/docs", redoc_url=None, openapi_url="/openapi.json",
)
DB = Annotated[Session, Depends(get_db)]
_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)
_bearer = HTTPBearer(auto_error=False)


def require_key(key: str | None = Security(_key_header),
                bearer: HTTPAuthorizationCredentials | None = Security(_bearer)):
    token = key or (bearer.credentials if bearer else None)
    row = check_api_key(token)
    if row is None:
        raise HTTPException(status_code=401, detail="Chave de API ausente ou inválida.")
    return row


Auth = Depends(require_key)


def _iso(dt):
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def plate_json(e: PlateEvent) -> dict:
    return {"id": e.id, "camera_id": e.camera_id, "camera": e.camera_name,
            "plate": e.corrected_text or e.plate, "plate_display": display_plate(e.corrected_text or e.plate),
            "read_as": e.plate, "format": e.plate_format,
            "confidence": round(e.confidence, 3), "review_status": e.status,
            "access_status": e.access_status, "access_label": ACCESS_LABELS.get(e.access_status, ""),
            "alert": e.alert, "alert_acknowledged": e.alert_ack,
            "first_seen": _iso(e.created_at), "last_seen": _iso(e.last_seen_at), "sightings": e.sightings,
            "crop_url": f"/api/v1/plates/{e.id}/crop.jpg", "frame_url": f"/api/v1/plates/{e.id}/frame.jpg"}


# ---------------- status e câmeras ----------------
@api.get("/status", tags=["Sistema"], dependencies=[Auth])
def status():
    from .analysis import WORKER
    from .hub import HUBS
    st = WORKER.status()
    return {"analysis_running": st["running"], "interval": st["interval"], "last_error": st["last_error"],
            "cameras": {str(k): {"state": v["state"], "decoder": v["decoder"], "fps": v["fps"]}
                        for k, v in HUBS.status().items() if not v["stopped"]}}


@api.get("/cameras", tags=["Câmeras"], dependencies=[Auth])
def cameras(db: DB):
    # A URL RTSP (com usuário e senha da câmera) nunca sai pela API.
    return [{"id": c.id, "name": c.name, "location": c.location, "detection_types": c.detection_types.split(","),
             "analysis_enabled": c.analysis_enabled, "trigger_mode": c.trigger_mode}
            for c in db.query(Camera).order_by(Camera.id).all()]


@api.get("/cameras/{camera_id}/snapshot.jpg", tags=["Câmeras"], dependencies=[Auth],
         response_class=Response, responses={200: {"content": {"image/jpeg": {}}}})
def snapshot(camera_id: int, db: DB):
    from .hub import HUBS
    from .media import CaptureError
    camera = db.get(Camera, camera_id)
    if not camera:
        raise HTTPException(status_code=404, detail="Câmera não encontrada")
    try:
        data = HUBS.for_camera(camera).latest(max_age=1.0, timeout=20.0)
    except CaptureError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return Response(content=data, media_type="image/jpeg")


# ---------------- leituras de placas ----------------
@api.get("/plates", tags=["Placas"], dependencies=[Auth])
def plates(db: DB, since_id: int = Query(0, description="Só leituras com id maior (para buscar novidades)"),
           since: datetime | None = Query(None, description="Só leituras a partir desta data/hora (ISO 8601)"),
           camera_id: int | None = None, plate: str | None = None,
           access: Literal["authorized", "not_authorized", "blocked", "expired", "unknown"] | None = None,
           include_false_positives: bool = False, limit: int = Query(100, ge=1, le=1000)):
    q = db.query(PlateEvent).filter(PlateEvent.id > since_id)
    if since:
        q = q.filter(PlateEvent.created_at >= since)
    if camera_id is not None:
        q = q.filter(PlateEvent.camera_id == camera_id)
    if plate:
        target = canonical_plate(plate)
        q = q.filter((PlateEvent.plate == clean(plate)) | (PlateEvent.corrected_text == clean(plate))
                     | (PlateEvent.plate == target) | (PlateEvent.corrected_text == target))
    if access:
        q = q.filter(PlateEvent.access_status == access)
    if not include_false_positives:
        q = q.filter(PlateEvent.status != "false_positive")
    order = PlateEvent.id.asc() if since_id else PlateEvent.id.desc()
    return [plate_json(e) for e in q.order_by(order).limit(limit).all()]


def _plate_event(db: Session, event_id: int) -> PlateEvent:
    e = db.get(PlateEvent, event_id)
    if not e:
        raise HTTPException(status_code=404, detail="Leitura não encontrada")
    return e


@api.get("/plates/{event_id}", tags=["Placas"], dependencies=[Auth])
def plate_detail(event_id: int, db: DB):
    return plate_json(_plate_event(db, event_id))


def _image(relative: str):
    from .media import data_path
    path = data_path(relative)
    if not path.exists():
        raise HTTPException(status_code=404, detail="Imagem não encontrada")
    return Response(content=path.read_bytes(), media_type="image/jpeg")


@api.get("/plates/{event_id}/crop.jpg", tags=["Placas"], dependencies=[Auth], response_class=Response)
def plate_crop(event_id: int, db: DB):
    return _image(_plate_event(db, event_id).crop_path)


@api.get("/plates/{event_id}/frame.jpg", tags=["Placas"], dependencies=[Auth], response_class=Response)
def plate_frame(event_id: int, db: DB):
    return _image(_plate_event(db, event_id).frame_path)


# ---------------- alertas ----------------
@api.get("/alerts", tags=["Alertas"], dependencies=[Auth])
def alerts(db: DB, open_only: bool = True, limit: int = Query(50, ge=1, le=500)):
    q = db.query(PlateEvent).filter(PlateEvent.alert.is_(True))
    if open_only:
        q = q.filter(PlateEvent.alert_ack.is_(False))
    return [plate_json(e) for e in q.order_by(PlateEvent.id.desc()).limit(limit).all()]


@api.post("/alerts/{event_id}/ack", tags=["Alertas"], dependencies=[Auth])
def ack(event_id: int, db: DB):
    e = _plate_event(db, event_id)
    e.alert_ack = True
    db.commit()
    return {"ok": True}


# ---------------- lista de acesso ----------------
class AuthorizedApiIn(BaseModel):
    plate: str = Field(min_length=7, max_length=8)
    kind: Literal["allowed", "blocked"] = "allowed"
    owner: str = Field(default="", max_length=120)
    unit: str = Field(default="", max_length=120)
    notes: str = Field(default="", max_length=1000)
    valid_from: datetime | None = None
    valid_until: datetime | None = None
    active: bool = True


def _auth_json(e: AuthorizedPlate) -> dict:
    return {"id": e.id, "plate": e.plate, "mercosul_equivalent": e.canonical, "kind": e.kind, "owner": e.owner,
            "unit": e.unit, "notes": e.notes, "active": e.active,
            "valid_from": e.valid_from.isoformat() if e.valid_from else None,
            "valid_until": e.valid_until.isoformat() if e.valid_until else None}


@api.get("/authorized", tags=["Lista de acesso"], dependencies=[Auth])
def authorized_list(db: DB, plate: str | None = None):
    q = db.query(AuthorizedPlate)
    if plate:
        q = q.filter(AuthorizedPlate.canonical == canonical_plate(plate))
    return [_auth_json(e) for e in q.order_by(AuthorizedPlate.plate).all()]


@api.put("/authorized", tags=["Lista de acesso"], dependencies=[Auth],
         description="Cria ou atualiza pela placa (ABC1234 e ABC1C34 são a mesma).")
def authorized_upsert(payload: AuthorizedApiIn, db: DB):
    plate = clean(payload.plate)
    if plate_format(plate) == "invalida":
        raise HTTPException(status_code=400, detail="Use o formato ABC1234 ou ABC1D23.")
    canon = canonical_plate(plate)
    entry = db.query(AuthorizedPlate).filter(AuthorizedPlate.canonical == canon).first()
    data = dict(plate=plate, canonical=canon, kind=payload.kind, owner=payload.owner, unit=payload.unit,
                notes=payload.notes, active=payload.active,
                valid_from=payload.valid_from.date() if payload.valid_from else None,
                valid_until=payload.valid_until.date() if payload.valid_until else None)
    created = entry is None
    if created:
        entry = AuthorizedPlate(**data)
        db.add(entry)
    else:
        for k, v in data.items():
            setattr(entry, k, v)
    db.commit()
    db.refresh(entry)
    return {"created": created, **_auth_json(entry)}


@api.delete("/authorized/{plate}", tags=["Lista de acesso"], dependencies=[Auth])
def authorized_delete(plate: str, db: DB):
    entry = db.query(AuthorizedPlate).filter(AuthorizedPlate.canonical == canonical_plate(plate)).first()
    if not entry:
        raise HTTPException(status_code=404, detail="Placa não está na lista.")
    db.delete(entry)
    db.commit()
    return {"deleted": True}


# ---------------- sensores ----------------
@api.api_route("/sensors/trigger/{token}", methods=["GET", "POST"], tags=["Sensores"],
               description="Acionamento por dispositivos simples (ESP32, Shelly, controladora, evento da câmera). "
                           "O token do sensor no caminho substitui a chave de API. "
                           "state: pulse (padrão, abre a janela de leitura), on (acionado até receber off), off.")
def sensor_trigger(token: str, request: Request, db: DB,
                   state: Literal["pulse", "on", "off"] = "pulse"):
    sensor = db.query(Sensor).filter(Sensor.token == token).first()
    if sensor is None:
        raise HTTPException(status_code=404, detail="Sensor não encontrado.")
    try:
        return fire_sensor(sensor.id, state, f"HTTP {request.client.host if request.client else ''}")
    except LookupError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@api.post("/sensors/{sensor_id}/trigger", tags=["Sensores"], dependencies=[Auth])
def sensor_trigger_by_key(sensor_id: int, request: Request, state: Literal["pulse", "on", "off"] = "pulse"):
    try:
        return fire_sensor(sensor_id, state, f"API {request.client.host if request.client else ''}")
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
