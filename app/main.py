import asyncio
import json
import logging
import os
import struct
import threading
import time
import random
import shutil
import subprocess
import tempfile
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.concurrency import run_in_threadpool
from fastapi.staticfiles import StaticFiles
from sqlalchemy import case, func
from sqlalchemy.orm import Session

from .access import ACCESS_LABELS, apply_access, check_access, export_csv, import_csv
from .analysis import WORKER
from .database import Base, SessionLocal, engine, get_db, run_migrations
from . import gpu
from .api_v1 import api as api_v1
from .integrations import EVENT_TYPES, SENSOR_STATE, WEBHOOKS, fire_sensor, hash_key, new_api_key
from .hub import DECODE, HUBS, LAST_FRAMES, full_width_for
from .media import DATA_DIR, PLATES_DIR, CaptureError, binary, data_path, read_image, save_jpeg
from .models import ApiKey, AppSetting, AuthorizedPlate, Camera, Sensor, SensorEvent, Webhook, CharCorrection, ObjectEvent, OCREvent, PlateEvent, utcnow
from .schemas import (AnalysisSettings, AuthorizedImport, AuthorizedIn, CameraCreate, CameraOut, NamedIn, PlateReview,
                      RereadRequest, SensorIn, WebhookIn)
from .vision.engine import ENGINE, crop_box
from .vision.plates import canonical_plate, clean, confusions_from_correction, plate_format

run_migrations()
Base.metadata.create_all(bind=engine)

app = FastAPI(title="VisionCore Local", version="0.7.0", docs_url=None, redoc_url=None, openapi_url=None)
log = logging.getLogger("visioncore")
ROOT = Path(__file__).resolve().parent
DB = Annotated[Session, Depends(get_db)]
VALID_TYPES = ("plate", "vehicle", "person", "text")


def iso_utc(dt: datetime | None) -> str | None:
    """SQLite devolve datas sem fuso; elas são gravadas em UTC, então marcamos explicitamente."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def camera_out(camera: Camera) -> dict:
    try:
        roi = json.loads(camera.roi) if camera.roi else None
    except ValueError:
        roi = None
    return {"id": camera.id, "name": camera.name, "location": camera.location or "", "rtsp_url": camera.rtsp_url,
            "roi": roi, "detection_types": [t for t in (camera.detection_types or "").split(",") if t],
            "analysis_enabled": bool(camera.analysis_enabled),
            "alert_unauthorized": bool(camera.alert_unauthorized),
            "plate_absence_s": camera.plate_absence_s, "plate_repeat_s": camera.plate_repeat_s,
            "trigger_mode": camera.trigger_mode, "trigger_window_s": camera.trigger_window_s,
            "motion_threshold": camera.motion_threshold, "plate_strict": bool(camera.plate_strict),
            "analysis_zoom": camera.analysis_zoom, "native_resolution": bool(camera.native_resolution)}


def get_camera(db: Session, camera_id: int) -> Camera:
    camera = db.get(Camera, camera_id)
    if not camera:
        raise HTTPException(status_code=404, detail="Câmera não encontrada")
    return camera


def check_rtsp(url: str):
    # MVP local: valida formato básico. Segurança/allowlist será reforçada antes de produção.
    if not url.lower().startswith(("rtsp://", "rtsps://")):
        raise HTTPException(status_code=400, detail="A URL deve começar com rtsp:// ou rtsps://")


# ------------------------------------------------------------------ câmeras
@app.get("/api/cameras", response_model=list[CameraOut])
def list_cameras(db: DB):
    return [camera_out(c) for c in db.query(Camera).order_by(Camera.id.desc()).all()]


@app.post("/api/cameras", response_model=CameraOut, status_code=201)
def create_camera(payload: CameraCreate, db: DB):
    check_rtsp(payload.rtsp_url)
    camera = Camera(name=payload.name.strip(), location=payload.location.strip(), rtsp_url=payload.rtsp_url.strip(),
                    detection_types="plate", analysis_enabled=True)
    db.add(camera)
    db.commit()
    db.refresh(camera)
    return camera_out(camera)


@app.put("/api/cameras/{camera_id}", response_model=CameraOut)
def update_camera(camera_id: int, payload: CameraCreate, db: DB):
    camera = get_camera(db, camera_id)
    check_rtsp(payload.rtsp_url)
    camera.name = payload.name.strip()
    camera.location = payload.location.strip()
    camera.rtsp_url = payload.rtsp_url.strip()
    db.commit()
    db.refresh(camera)
    HUBS.stop(camera.id)  # a próxima leitura conecta com a URL nova
    return camera_out(camera)


@app.put("/api/cameras/{camera_id}/analysis", response_model=CameraOut)
def update_analysis(camera_id: int, payload: AnalysisSettings, db: DB):
    camera = get_camera(db, camera_id)
    if payload.roi is not None:
        if len(payload.roi) < 3:
            raise HTTPException(status_code=400, detail="A área precisa de pelo menos 3 pontos.")
        if len(payload.roi) > 64:
            raise HTTPException(status_code=400, detail="A área aceita no máximo 64 pontos.")
        for point in payload.roi:
            if len(point) != 2 or not all(0.0 <= v <= 1.0 for v in point):
                raise HTTPException(status_code=400, detail="Pontos da área devem estar entre 0 e 1.")
        camera.roi = json.dumps([[round(x, 5), round(y, 5)] for x, y in payload.roi])
    else:
        camera.roi = None
    camera.detection_types = ",".join(t for t in VALID_TYPES if t in payload.detection_types)
    camera.analysis_enabled = payload.enabled
    camera.alert_unauthorized = payload.alert_unauthorized
    camera.plate_absence_s = payload.plate_absence_s
    camera.plate_repeat_s = payload.plate_repeat_s
    camera.trigger_mode = payload.trigger_mode
    camera.trigger_window_s = payload.trigger_window_s
    camera.motion_threshold = payload.motion_threshold
    camera.plate_strict = payload.plate_strict
    camera.analysis_zoom = payload.analysis_zoom
    camera.native_resolution = payload.native_resolution
    db.commit()
    db.refresh(camera)
    return camera_out(camera)


@app.delete("/api/cameras/{camera_id}", status_code=204)
def delete_camera(camera_id: int, db: DB):
    camera = get_camera(db, camera_id)
    db.delete(camera)
    db.commit()
    HUBS.stop(camera_id)


@app.post("/api/cameras/{camera_id}/test")
def test_camera(camera_id: int, db: DB):
    camera = get_camera(db, camera_id)
    cmd = [binary("ffprobe"), "-v", "error", "-rtsp_transport", "tcp",
           "-show_entries", "stream=codec_name,width,height,r_frame_rate",
           "-of", "json", camera.rtsp_url]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=12)
    except FileNotFoundError:
        raise HTTPException(status_code=500, detail="FFprobe não encontrado. Instale FFmpeg e adicione-o ao PATH.")
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="Tempo esgotado ao conectar à câmera.")
    if result.returncode != 0:
        # Não devolver stderr, pois pode conter a URL e credenciais.
        raise HTTPException(status_code=502, detail="Falha ao conectar. Confira endereço, credenciais, rota e stream.")
    try:
        info = json.loads(result.stdout)
    except json.JSONDecodeError:
        info = {}
    streams = info.get("streams", [])
    video = next((s for s in streams if "width" in s), streams[0] if streams else {})
    return {"status": "online", "codec": video.get("codec_name"), "width": video.get("width"),
            "height": video.get("height"), "fps": video.get("r_frame_rate")}


BOUNDARY = "visioncoreframe"


def _part(frame: bytes) -> bytes:
    return (f"--{BOUNDARY}\r\nContent-Type: image/jpeg\r\nContent-Length: {len(frame)}\r\n\r\n").encode() + frame + b"\r\n"


@app.get("/api/cameras/{camera_id}/live")
async def live_camera(camera_id: int):
    db = SessionLocal()
    try:
        camera = get_camera(db, camera_id)
        url, width = camera.rtsp_url, full_width_for(camera)
    finally:
        db.close()
    hub = HUBS.get(camera_id, url, width)
    hub.add_viewer()
    try:
        # Se a câmera já está conectada (outra tela, análise), o quadro sai na hora.
        first = await run_in_threadpool(hub.latest, 5.0, 25.0, "preview")
    except CaptureError as exc:
        hub.remove_viewer()
        log.warning("Stream da câmera %s falhou: %s", camera_id, exc)
        raise HTTPException(status_code=502, detail=f"Stream indisponível: {exc}")

    async def frames():
        seq = -1
        try:
            yield _part(first)
            seq = hub.seq
            while not hub.stopped:
                seq, frame = await run_in_threadpool(hub.wait_next, seq, 1.0)
                if frame is not None:
                    yield _part(frame)
        finally:
            hub.remove_viewer()

    return StreamingResponse(frames(), media_type=f"multipart/x-mixed-replace; boundary={BOUNDARY}",
                             headers={"Cache-Control": "no-store"})


@app.get("/api/cameras/{camera_id}/last.jpg")
def last_frame(camera_id: int):
    """Último quadro conhecido, exibido enquanto o stream conecta."""
    cached = LAST_FRAMES.get(camera_id)
    if not cached:
        raise HTTPException(status_code=404, detail="Nenhuma imagem recente desta câmera.")
    frame, taken = cached
    return Response(content=frame, media_type="image/jpeg",
                    headers={"Cache-Control": "no-store", "X-Frame-Time": str(int(taken))})


@app.post("/api/cameras/{camera_id}/snapshot")
def snapshot_camera(camera_id: int, db: DB):
    camera = get_camera(db, camera_id)
    try:
        data = HUBS.for_camera(camera).latest(max_age=1.0, timeout=20.0)
    except CaptureError as exc:
        raise HTTPException(status_code=502, detail=f"Não foi possível capturar imagem: {exc}")
    return Response(content=data, media_type="image/jpeg",
                    headers={"Content-Disposition": f'attachment; filename="camera_{camera.id}.jpg"'})


@app.get("/api/streams")
def streams_status():
    return HUBS.status()


# ------------------------------------------------------------------ vídeo ao vivo (WebSocket)
# Uma única conexão por página carrega o vídeo de todas as câmeras visíveis. O navegador limita
# ~6 conexões HTTP por endereço, o que antes travava a grade em 4 streams.
def _camera_url(camera_id: int) -> tuple[str, int] | None:
    db = SessionLocal()
    try:
        camera = db.get(Camera, camera_id)
        return (camera.rtsp_url, full_width_for(camera)) if camera else None
    finally:
        db.close()


@app.websocket("/ws/live")
async def live_ws(ws: WebSocket):
    await ws.accept()
    subs: dict[int, dict] = {}
    settings = {"fps": 8, "hq": None}  # hq: câmera ampliada com zoom recebe o quadro completo

    async def subscribe(ids: list[int]):
        wanted = {int(i) for i in ids[:200]}
        for cid in list(subs):
            if cid not in wanted:
                subs.pop(cid)["hub"].remove_viewer()
        for cid in wanted - subs.keys():
            target = await run_in_threadpool(_camera_url, cid)
            if target is None:
                continue
            url = target
            hub = HUBS.get(cid, *target)
            hub.add_viewer()
            subs[cid] = {"hub": hub, "seq": -1, "last": 0.0, "state": None, "url": url}

    async def receiver():
        while True:
            msg = await ws.receive_json()
            if "fps" in msg:
                settings["fps"] = max(1, min(int(msg["fps"]), 15))
            if "subscribe" in msg:
                await subscribe(msg["subscribe"])
            if "hq" in msg:
                settings["hq"] = int(msg["hq"]) if msg["hq"] else None

    recv_task = asyncio.create_task(receiver())
    try:
        while not recv_task.done():
            now = time.monotonic()
            interval = 1.0 / settings["fps"]
            for cid, sub in list(subs.items()):
                hub = sub["hub"]
                if hub.stopped:  # câmera editada ou modo de GPU alterado: reconecta
                    hub.remove_viewer()
                    hub = HUBS.get(cid, *(await run_in_threadpool(_camera_url, cid) or sub["url"]))
                    hub.add_viewer()
                    sub.update(hub=hub, seq=-1)
                state = hub.state()
                if state != sub["state"]:
                    sub["state"] = state
                    await ws.send_json({"type": "state", "camera_id": cid, "state": state[0], "message": state[1],
                                        "decoder": hub.decoder})
                slot = hub.full if settings["hq"] == cid and hub.full.frame is not None else hub.preview
                kind = "full" if slot is hub.full else "preview"
                if sub.get("kind") != kind:
                    sub["kind"], sub["seq"] = kind, -1
                frame = slot.frame
                if frame is not None and slot.seq != sub["seq"] and now - sub["last"] >= interval:
                    sub["seq"], sub["last"] = slot.seq, now
                    # Envio aguardado: se a rede/navegador estiver lento, quadros antigos são pulados.
                    await ws.send_bytes(struct.pack(">I", cid) + frame)
            await asyncio.sleep(0.02)
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        recv_task.cancel()
        for sub in subs.values():
            sub["hub"].remove_viewer()


# ------------------------------------------------------------------ sistema e GPU
def _get_setting(key: str, default: str) -> str:
    db = SessionLocal()
    try:
        row = db.get(AppSetting, key)
        return row.value if row else default
    finally:
        db.close()


def _set_setting(key: str, value: str):
    db = SessionLocal()
    try:
        row = db.get(AppSetting, key)
        if row:
            row.value = value
        else:
            db.add(AppSetting(key=key, value=value))
        db.commit()
    finally:
        db.close()


@app.on_event("startup")
def _startup():
    DECODE["mode"] = _get_setting("decode_mode", DECODE["mode"])
    autostart = _get_setting("analysis_autostart", "0")
    if autostart.isdigit() and int(autostart) >= 2:
        WORKER.start(int(autostart))
        log.info("Análise retomada automaticamente (intervalo %s s)", autostart)
    threading.Thread(target=gpu.probe, daemon=True).start()  # testa a GPU sem atrasar o início
    try:
        import psutil
        psutil.cpu_percent(interval=None)  # inicializa a medição de CPU
    except ImportError:
        pass


@app.get("/api/system")
def system_info(db: DB):
    from .vision.engine import ENGINE
    probe = gpu.probe()
    names = {c.id: c.name for c in db.query(Camera).all()}
    streams = [{"camera_id": cid, "name": names.get(cid, f"Câmera {cid}"), **info}
               for cid, info in sorted(HUBS.status().items()) if not info["stopped"]]
    torch = gpu.torch_info()
    nvidia = gpu.nvidia_smi()
    warnings = []
    if nvidia and torch.get("installed") and not torch.get("cuda_available"):
        warnings.append("Há GPU NVIDIA, mas o PyTorch instalado é só para CPU: placas e OCR estão rodando na CPU. "
                        "Instale o PyTorch com CUDA (veja o README).")
    if nvidia and "cuda" not in probe["working"]:
        warnings.append("Há GPU NVIDIA, mas o FFmpeg não consegue usar o NVDEC. Use um FFmpeg com suporte a CUDA "
                        "(ex.: build \"full\" do gyan.dev ou do BtbN) e driver NVIDIA atualizado.")
    analysis = WORKER.status()
    activity = [{"camera_id": int(cid), "name": names.get(int(cid), f"Câmera {cid}"), **info}
                for cid, info in sorted(analysis["cameras"].items(), key=lambda kv: int(kv[0]))]
    if analysis["stalled"]:
        warnings.insert(0, f"A análise está sem completar um ciclo há {analysis['stalled_for']} s "
                           f"(fase: {analysis['phase']}). Pare e inicie de novo em Eventos; se repetir, veja o console.")
    return {
        "analysis": {"running": analysis["running"], "phase": analysis["phase"], "stalled": analysis["stalled"],
                     "last_error": analysis["last_error"], "activity": activity},
        "decode": {"mode": DECODE["mode"], "active": gpu.resolve(DECODE["mode"]), "options": gpu.LABELS, **probe},
        "processing": {"device": ENGINE.device, "gpu_name": ENGINE.gpu_name, "torch": torch,
                       "half_precision": ENGINE.device == "cuda"},
        "nvidia": nvidia,
        "load": gpu.system_load(),
        "streams": streams,
        "settings": {"preview_fps": hub_settings()["preview_fps"], "preview_width": hub_settings()["preview_width"],
                     "full_fps": hub_settings()["full_fps"], "linger": hub_settings()["linger"]},
        "warnings": warnings,
    }


def hub_settings() -> dict:
    from . import hub
    return {"preview_fps": hub.PREVIEW_FPS, "preview_width": hub.PREVIEW_WIDTH, "full_fps": hub.FULL_FPS,
            "linger": hub.LINGER}


@app.put("/api/system/decode")
def set_decode_mode(payload: dict):
    mode = str(payload.get("mode", "auto"))
    if mode not in ("auto", "none", *gpu.LABELS.keys()):
        raise HTTPException(status_code=400, detail="Modo de decodificação inválido.")
    if mode not in ("auto", "none") and mode not in gpu.probe()["working"]:
        raise HTTPException(status_code=400, detail=f"{gpu.LABELS.get(mode, mode)} não funcionou neste computador.")
    DECODE["mode"] = mode
    _set_setting("decode_mode", mode)
    HUBS.restart_all()  # câmeras reconectam com o novo modo
    return {"mode": mode, "active": gpu.resolve(mode)}


@app.post("/api/system/probe")
def reprobe():
    result = gpu.probe(force=True)
    HUBS.restart_all()
    return result


@app.on_event("shutdown")
def _stop_streams():
    HUBS.stop_all()


# ------------------------------------------------------------------ análise
@app.get("/api/analysis/status")
def analysis_status():
    return WORKER.status()


@app.post("/api/analysis/start")
def analysis_start(interval: int = 5):
    if interval < 2 or interval > 120:
        raise HTTPException(status_code=400, detail="Intervalo deve ficar entre 2 e 120 segundos.")
    try:
        message = WORKER.start(interval)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    _set_setting("analysis_autostart", str(interval))  # retoma sozinha se o computador reiniciar
    return {"running": True, "message": message}


@app.post("/api/analysis/stop")
def analysis_stop():
    WORKER.stop()
    _set_setting("analysis_autostart", "0")
    return {"running": False, "message": "Parada solicitada; a captura em andamento será concluída."}


# Compatibilidade com a versão anterior da interface
app.add_api_route("/api/ocr/status", analysis_status, methods=["GET"])
app.add_api_route("/api/ocr/start", analysis_start, methods=["POST"])
app.add_api_route("/api/ocr/stop", analysis_stop, methods=["POST"])


# ------------------------------------------------------------------ eventos
def _limit(limit: int) -> int:
    return max(1, min(limit, 500))


@app.get("/api/ocr/events")
def ocr_events(db: DB, limit: int = 100, camera_id: int | None = None):
    query = db.query(OCREvent)
    if camera_id is not None:
        query = query.filter(OCREvent.camera_id == camera_id)
    events = query.order_by(OCREvent.created_at.desc()).limit(_limit(limit)).all()
    return [{"id": e.id, "camera_id": e.camera_id, "camera_name": e.camera_name, "text": e.recognized_text,
             "confidence": e.confidence, "created_at": iso_utc(e.created_at)} for e in events]


@app.delete("/api/ocr/events")
def clear_ocr_events(db: DB):
    db.query(OCREvent).delete()
    db.commit()
    return {"message": "Histórico de texto limpo."}


@app.get("/api/objects/events")
def object_events(db: DB, limit: int = 100, kind: str | None = None):
    query = db.query(ObjectEvent)
    if kind:
        query = query.filter(ObjectEvent.kind == kind)
    events = query.order_by(ObjectEvent.created_at.desc()).limit(_limit(limit)).all()
    return [{"id": e.id, "camera_id": e.camera_id, "camera_name": e.camera_name, "kind": e.kind,
             "labels": e.labels, "count": e.count, "confidence": e.confidence,
             "created_at": iso_utc(e.created_at)} for e in events]


@app.delete("/api/objects/events")
def clear_object_events(db: DB):
    db.query(ObjectEvent).delete()
    db.commit()
    return {"message": "Histórico de veículos e pessoas limpo."}


def plate_out(e: PlateEvent) -> dict:
    return {"id": e.id, "camera_id": e.camera_id, "camera_name": e.camera_name, "plate": e.plate,
            "final_plate": e.corrected_text or e.plate, "raw_text": e.raw_text, "format": e.plate_format,
            "confidence": e.confidence, "det_confidence": e.det_confidence, "detector": e.detector,
            "bbox": json.loads(e.bbox), "frame_w": e.frame_w, "frame_h": e.frame_h, "status": e.status,
            "corrected_text": e.corrected_text, "reviewed_at": iso_utc(e.reviewed_at),
            "access_status": e.access_status, "access_label": ACCESS_LABELS.get(e.access_status, ""),
            "last_seen_at": iso_utc(e.last_seen_at), "sightings": e.sightings,
            "authorized_id": e.authorized_id, "alert": e.alert, "alert_ack": e.alert_ack,
            "created_at": iso_utc(e.created_at)}


@app.get("/api/plates")
def list_plates(db: DB, limit: int = 100, status: str | None = None, camera_id: int | None = None,
                q: str | None = None, include_false_positives: bool = False, access: str | None = None):
    query = db.query(PlateEvent)
    if access == "alert":
        query = query.filter(PlateEvent.access_status.in_(["not_authorized", "blocked", "expired"]))
    elif access:
        query = query.filter(PlateEvent.access_status == access)
    if status == "reviewed":
        query = query.filter(PlateEvent.status != "pending")
    elif status:
        query = query.filter(PlateEvent.status == status)
    elif not include_false_positives:
        query = query.filter(PlateEvent.status != "false_positive")
    if camera_id is not None:
        query = query.filter(PlateEvent.camera_id == camera_id)
    if q:
        term = f"%{clean(q)}%"
        query = query.filter((PlateEvent.plate.like(term)) | (PlateEvent.corrected_text.like(term)))
    order = PlateEvent.created_at.asc() if status == "pending" else PlateEvent.created_at.desc()
    return [plate_out(e) for e in query.order_by(order).limit(_limit(limit)).all()]


@app.get("/api/plates/summary")
def plates_summary(db: DB, q: str | None = None, limit: int = 200):
    """Placas reconhecidas, agrupadas. Usa o texto corrigido quando houver revisão."""
    final = func.coalesce(PlateEvent.corrected_text, PlateEvent.plate)
    reviewed = func.sum(case((PlateEvent.status.in_(["confirmed", "corrected"]), 1), else_=0))
    query = (db.query(final.label("plate"), func.count(PlateEvent.id), func.min(PlateEvent.created_at),
                      func.max(PlateEvent.created_at), func.max(PlateEvent.confidence),
                      func.group_concat(PlateEvent.camera_name.distinct()), reviewed)
             .filter(PlateEvent.status != "false_positive",
                     (PlateEvent.plate_format != "invalida") | (PlateEvent.corrected_text.isnot(None))))
    if q:
        query = query.filter(final.like(f"%{clean(q)}%"))
    rows = query.group_by(final).order_by(func.max(PlateEvent.created_at).desc()).limit(2000).all()
    # Junta a forma antiga e a Mercosul da mesma placa (ABC1234 = ABC1C34).
    merged: dict[str, dict] = {}
    for plate, count, first, last, conf, cams, rev in rows:
        key = canonical_plate(plate)
        item = merged.get(key)
        cams_set = {c for c in (cams or "").split(",") if c}
        if item is None:
            merged[key] = {"plate": plate, "forms": {plate}, "count": count, "first": first, "last": last,
                           "conf": conf, "cams": cams_set, "rev": bool(rev)}
            continue
        item["forms"].add(plate)
        item["count"] += count
        item["first"] = min(item["first"], first)
        if last > item["last"]:
            item["last"], item["plate"] = last, plate  # exibe a forma vista por último
        item["conf"] = max(item["conf"], conf)
        item["cams"] |= cams_set
        item["rev"] = item["rev"] or bool(rev)
    now = datetime.now(timezone.utc)
    out = []
    for item in sorted(merged.values(), key=lambda i: i["last"], reverse=True)[:_limit(limit)]:
        access, entry = check_access(db, item["plate"], now)
        out.append({"plate": item["plate"], "other_forms": sorted(item["forms"] - {item["plate"]}),
                    "format": plate_format(item["plate"]), "count": item["count"],
                    "first_seen": iso_utc(item["first"]), "last_seen": iso_utc(item["last"]),
                    "best_confidence": item["conf"], "cameras": sorted(item["cams"]), "reviewed": item["rev"],
                    "access_status": access, "access_label": ACCESS_LABELS[access],
                    "owner": entry.owner if entry else "", "unit": entry.unit if entry else ""})
    return out


def _event(db: Session, event_id: int) -> PlateEvent:
    event = db.get(PlateEvent, event_id)
    if not event:
        raise HTTPException(status_code=404, detail="Leitura de placa não encontrada")
    return event


def _image_response(relative: str):
    try:
        path = data_path(relative)
    except ValueError:
        raise HTTPException(status_code=400, detail="Caminho inválido")
    if not path.exists():
        raise HTTPException(status_code=404, detail="Imagem não encontrada")
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "no-cache"})


@app.get("/api/plates/{event_id}/frame.jpg")
def plate_frame(event_id: int, db: DB):
    return _image_response(_event(db, event_id).frame_path)


@app.get("/api/plates/{event_id}/crop.jpg")
def plate_crop(event_id: int, db: DB):
    return _image_response(_event(db, event_id).crop_path)


@app.get("/api/plates/{event_id}/plate.jpg")
def plate_processed(event_id: int, db: DB):
    return _image_response(_event(db, event_id).processed_path)


def _apply_bbox(event: PlateEvent, bbox: list[float]):
    """Recorta de novo a partir do quadro original quando o usuário ajusta a caixa."""
    if len(bbox) != 4:
        raise HTTPException(status_code=400, detail="A caixa precisa de 4 valores: x1, y1, x2, y2.")
    x1, y1, x2, y2 = bbox
    x1, x2 = sorted((max(0.0, min(x1, event.frame_w)), max(0.0, min(x2, event.frame_w))))
    y1, y2 = sorted((max(0.0, min(y1, event.frame_h)), max(0.0, min(y2, event.frame_h))))
    if x2 - x1 < 8 or y2 - y1 < 4:
        raise HTTPException(status_code=400, detail="A caixa ficou pequena demais.")
    frame = read_image(event.frame_path)
    if frame is None:
        raise HTTPException(status_code=404, detail="Quadro original não está mais disponível.")
    box = [round(x1, 1), round(y1, 1), round(x2, 1), round(y2, 1)]
    crop = crop_box(frame, box)
    save_jpeg(event.crop_path, crop)
    event.bbox = json.dumps(box)
    return crop


@app.post("/api/plates/{event_id}/review")
def review_plate(event_id: int, payload: PlateReview, db: DB):
    event = _event(db, event_id)
    if payload.bbox is not None and payload.action != "false_positive":
        _apply_bbox(event, payload.bbox)
    action = payload.action
    text = clean(payload.text or "")
    if action == "confirm" and text and text != event.plate:
        action = "correct"
    if action == "correct":
        if plate_format(text) == "invalida":
            raise HTTPException(status_code=400, detail="Use o formato ABC1234 (antiga) ou ABC1D23 (Mercosul).")
        for kind, read, true in confusions_from_correction(event.ocr_window, text):
            row = (db.query(CharCorrection)
                   .filter_by(position_kind=kind, read_char=read, true_char=true).first())
            if row:
                row.count += 1
            else:
                db.add(CharCorrection(position_kind=kind, read_char=read, true_char=true, count=1))
        event.corrected_text = text if text != event.plate else None
        event.status = "corrected" if text != event.plate else "confirmed"
    elif action == "confirm":
        if event.plate_format == "invalida":
            raise HTTPException(status_code=400, detail="Leitura fora do formato de placa. Digite a placa correta antes de confirmar.")
        event.status = "confirmed"
        event.corrected_text = None
    elif action == "false_positive":
        event.status = "false_positive"
    else:  # reset
        event.status = "pending"
        event.corrected_text = None
    event.reviewed_at = None if action == "reset" else utcnow()
    apply_access(db, event)
    db.commit()
    db.refresh(event)
    return plate_out(event)


@app.post("/api/plates/{event_id}/reread")
def reread_plate(event_id: int, payload: RereadRequest, db: DB):
    event = _event(db, event_id)
    if payload.bbox is not None:
        crop = _apply_bbox(event, payload.bbox)
    else:
        crop = read_image(event.crop_path)
        if crop is None:
            raise HTTPException(status_code=404, detail="Recorte não encontrado.")
    from .analysis import load_learned
    try:
        reading = ENGINE.recognize(crop, load_learned(db), strict=False)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    save_jpeg(event.processed_path, reading["processed"])
    event.plate, event.raw_text, event.ocr_window = reading["plate"], reading["raw_text"][:80], reading["window"][:16]
    event.plate_format, event.confidence = reading["format"], reading["confidence"]
    apply_access(db, event)
    db.commit()
    db.refresh(event)
    return plate_out(event)


@app.delete("/api/plates")
def clear_plates(db: DB):
    db.query(PlateEvent).delete()
    db.commit()
    shutil.rmtree(PLATES_DIR, ignore_errors=True)
    PLATES_DIR.mkdir(parents=True, exist_ok=True)
    return {"message": "Leituras de placas e imagens removidas."}


# ------------------------------------------------------------------ treinamento
@app.get("/api/training/stats")
def training_stats(db: DB):
    counts = dict(db.query(PlateEvent.status, func.count(PlateEvent.id)).group_by(PlateEvent.status).all())
    learned = db.query(CharCorrection).order_by(CharCorrection.count.desc()).limit(20).all()
    labeled_frames = (db.query(func.count(func.distinct(PlateEvent.frame_path)))
                      .filter(PlateEvent.status.in_(["confirmed", "corrected"])).scalar())
    return {"pending": counts.get("pending", 0), "confirmed": counts.get("confirmed", 0),
            "corrected": counts.get("corrected", 0), "false_positive": counts.get("false_positive", 0),
            "labeled_frames": labeled_frames,
            "learned_confusions": [{"kind": r.position_kind, "read": r.read_char, "true": r.true_char,
                                    "count": r.count, "active": r.count >= 2} for r in learned]}


@app.get("/api/training/export")
def training_export(background: BackgroundTasks, db: DB):
    """Exporta as amostras revisadas:
    - detector/: imagens + rótulos no formato YOLO (classe 0 = placa)
    - ocr/: recortes com o texto correto (labels.csv)
    - false_positives/: recortes marcados como não-placa
    """
    events = db.query(PlateEvent).filter(PlateEvent.status != "pending").all()
    pending_frames = {fp for (fp,) in db.query(PlateEvent.frame_path).filter(PlateEvent.status == "pending")}
    if not events:
        raise HTTPException(status_code=400, detail="Ainda não há amostras revisadas para exportar.")
    frames: dict[str, list[PlateEvent]] = {}
    for e in events:
        frames.setdefault(e.frame_path, []).append(e)

    tmp = tempfile.NamedTemporaryFile(prefix="visioncore_dataset_", suffix=".zip", delete=False)
    tmp.close()
    rng = random.Random(42)
    n_train = n_val = n_ocr = n_fp = 0
    with zipfile.ZipFile(tmp.name, "w", zipfile.ZIP_DEFLATED) as zf:
        for frame_path, items in sorted(frames.items()):
            # Quadros com leituras ainda pendentes ficam de fora: poderiam ter placas sem rótulo.
            if frame_path in pending_frames:
                continue
            try:
                frame_file = data_path(frame_path)
            except ValueError:
                continue
            if not frame_file.exists():
                continue
            split = "val" if rng.random() < 0.2 else "train"
            name = Path(frame_path).stem
            lines = []
            for e in items:
                if e.status not in ("confirmed", "corrected"):
                    continue
                x1, y1, x2, y2 = json.loads(e.bbox)
                cx, cy = (x1 + x2) / 2 / e.frame_w, (y1 + y2) / 2 / e.frame_h
                w, h = (x2 - x1) / e.frame_w, (y2 - y1) / e.frame_h
                lines.append(f"0 {cx:.6f} {cy:.6f} {w:.6f} {h:.6f}")
            zf.write(frame_file, f"detector/images/{split}/{name}.jpg")
            zf.writestr(f"detector/labels/{split}/{name}.txt", "\n".join(lines) + ("\n" if lines else ""))
            n_train += split == "train"
            n_val += split == "val"
        ocr_rows = ["arquivo,texto"]
        for e in events:
            try:
                crop_file = data_path(e.crop_path)
            except ValueError:
                continue
            if not crop_file.exists():
                continue
            if e.status in ("confirmed", "corrected"):
                fname = f"{e.id}.jpg"
                zf.write(crop_file, f"ocr/crops/{fname}")
                ocr_rows.append(f"{fname},{e.corrected_text or e.plate}")
                n_ocr += 1
            elif e.status == "false_positive":
                zf.write(crop_file, f"false_positives/{e.id}.jpg")
                n_fp += 1
        zf.writestr("ocr/labels.csv", "\n".join(ocr_rows) + "\n")
        zf.writestr("detector/data.yaml",
                    "path: .\ntrain: images/train\nval: images/val\nnames:\n  0: placa\n")
        zf.writestr("LEIA-ME.txt", (
            "Dataset exportado pelo VisionCore Local em "
            f"{datetime.now().strftime('%d/%m/%Y %H:%M')}\n\n"
            f"Detector (YOLO): {n_train} imagens de treino, {n_val} de validação.\n"
            f"OCR: {n_ocr} recortes com texto revisado.\nFalsos positivos: {n_fp} recortes.\n\n"
            "Para treinar o detector de placas:\n"
            "  python scripts/train_plate_detector.py caminho/para/detector/data.yaml\n"
            "Recomenda-se ao menos algumas centenas de imagens revisadas, de câmeras e\n"
            "horários variados, antes de esperar um ganho real de precisão.\n"))
    background.add_task(os.remove, tmp.name)
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    return FileResponse(tmp.name, media_type="application/zip", filename=f"visioncore_dataset_{stamp}.zip")


# ------------------------------------------------------------------ placas autorizadas
def authorized_out(e: AuthorizedPlate) -> dict:
    today = datetime.now().date()
    if not e.active:
        state = "inactive"
    elif e.kind == "blocked":
        state = "blocked"
    elif (e.valid_from and today < e.valid_from) or (e.valid_until and today > e.valid_until):
        state = "expired"
    else:
        state = "valid"
    return {"id": e.id, "plate": e.plate, "canonical": e.canonical, "kind": e.kind, "owner": e.owner, "unit": e.unit,
            "notes": e.notes, "valid_from": e.valid_from.isoformat() if e.valid_from else None,
            "valid_until": e.valid_until.isoformat() if e.valid_until else None, "active": e.active,
            "state": state, "updated_at": iso_utc(e.updated_at)}


def _authorized_data(payload: AuthorizedIn) -> dict:
    plate = clean(payload.plate)
    if plate_format(plate) == "invalida":
        raise HTTPException(status_code=400, detail="Use o formato ABC1234 (antiga) ou ABC1D23 (Mercosul).")
    if payload.valid_from and payload.valid_until and payload.valid_until < payload.valid_from:
        raise HTTPException(status_code=400, detail="A data final da validade é anterior à inicial.")
    return dict(plate=plate, canonical=canonical_plate(plate), kind=payload.kind, owner=payload.owner.strip(),
                unit=payload.unit.strip(), notes=payload.notes.strip(), valid_from=payload.valid_from,
                valid_until=payload.valid_until, active=payload.active)


def _check_duplicate(db: Session, canonical: str, own_id: int | None = None):
    other = db.query(AuthorizedPlate).filter(AuthorizedPlate.canonical == canonical).first()
    if other and other.id != own_id:
        same = "" if other.plate == canonical else f" (equivalente Mercosul de {other.plate})"
        raise HTTPException(status_code=409, detail=f"A placa já está na lista{same}.")


@app.get("/api/authorized")
def list_authorized(db: DB, q: str | None = None, kind: str | None = None):
    query = db.query(AuthorizedPlate)
    if q:
        term = f"%{q.strip()}%"
        plate_term = f"%{clean(q)}%"
        query = query.filter(AuthorizedPlate.plate.like(plate_term) | AuthorizedPlate.canonical.like(plate_term)
                             | AuthorizedPlate.owner.like(term) | AuthorizedPlate.unit.like(term))
    if kind in ("allowed", "blocked"):
        query = query.filter(AuthorizedPlate.kind == kind)
    return [authorized_out(e) for e in query.order_by(AuthorizedPlate.plate.asc()).limit(2000).all()]


@app.post("/api/authorized", status_code=201)
def create_authorized(payload: AuthorizedIn, db: DB, ack_event: int | None = None):
    data = _authorized_data(payload)
    _check_duplicate(db, data["canonical"])
    entry = AuthorizedPlate(**data)
    db.add(entry)
    db.flush()
    if ack_event is not None:  # "Autorizar placa" direto de um alerta
        event = db.get(PlateEvent, ack_event)
        if event:
            event.alert_ack = True
            apply_access(db, event)
    db.commit()
    db.refresh(entry)
    return authorized_out(entry)


@app.put("/api/authorized/{entry_id}")
def update_authorized(entry_id: int, payload: AuthorizedIn, db: DB):
    entry = db.get(AuthorizedPlate, entry_id)
    if not entry:
        raise HTTPException(status_code=404, detail="Placa não encontrada na lista.")
    data = _authorized_data(payload)
    _check_duplicate(db, data["canonical"], entry.id)
    for key, value in data.items():
        setattr(entry, key, value)
    db.commit()
    db.refresh(entry)
    return authorized_out(entry)


@app.delete("/api/authorized/{entry_id}", status_code=204)
def delete_authorized(entry_id: int, db: DB):
    entry = db.get(AuthorizedPlate, entry_id)
    if not entry:
        raise HTTPException(status_code=404, detail="Placa não encontrada na lista.")
    db.delete(entry)
    db.commit()


@app.post("/api/authorized/import")
def import_authorized(payload: AuthorizedImport, db: DB):
    result = import_csv(db, payload.csv)
    db.commit()
    return result


@app.get("/api/authorized/export")
def export_authorized(db: DB):
    entries = db.query(AuthorizedPlate).order_by(AuthorizedPlate.plate.asc()).all()
    stamp = datetime.now().strftime("%Y%m%d")
    return Response(content=export_csv(entries).encode("utf-8"), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="placas_autorizadas_{stamp}.csv"'})


# ------------------------------------------------------------------ alertas
@app.get("/api/alerts")
def list_alerts(db: DB, limit: int = 50, after_id: int = 0):
    rows = (db.query(PlateEvent)
            .filter(PlateEvent.alert.is_(True), PlateEvent.alert_ack.is_(False), PlateEvent.id > after_id)
            .order_by(PlateEvent.id.desc()).limit(_limit(limit)).all())
    total = (db.query(func.count(PlateEvent.id))
             .filter(PlateEvent.alert.is_(True), PlateEvent.alert_ack.is_(False)).scalar())
    return {"open": total, "items": [plate_out(e) for e in rows]}


@app.post("/api/alerts/{event_id}/ack")
def ack_alert(event_id: int, db: DB):
    event = _event(db, event_id)
    event.alert_ack = True
    db.commit()
    return {"ok": True}


@app.post("/api/alerts/ack-all")
def ack_all_alerts(db: DB):
    n = (db.query(PlateEvent).filter(PlateEvent.alert.is_(True), PlateEvent.alert_ack.is_(False))
         .update({PlateEvent.alert_ack: True}, synchronize_session=False))
    db.commit()
    return {"acknowledged": n}


@app.get("/api/overview")
def overview(db: DB):
    since = datetime.now(timezone.utc) - timedelta(hours=24)
    return {
        "cameras": db.query(func.count(Camera.id)).scalar(),
        "plates_24h": db.query(func.count(PlateEvent.id)).filter(
            PlateEvent.created_at >= since, PlateEvent.status != "false_positive",
            PlateEvent.plate_format != "invalida").scalar(),
        "pending_review": db.query(func.count(PlateEvent.id)).filter(PlateEvent.status == "pending").scalar(),
        "open_alerts": db.query(func.count(PlateEvent.id)).filter(
            PlateEvent.alert.is_(True), PlateEvent.alert_ack.is_(False)).scalar(),
        "authorized": db.query(func.count(AuthorizedPlate.id)).filter(AuthorizedPlate.active.is_(True)).scalar(),
    }



# ------------------------------------------------------------------ integrações (tela Integrações)
import secrets as _secrets
import socket as _socket

LOOPBACK = {"127.0.0.1", "::1", "localhost"}


class LocalOnlyMiddleware:
    """Interface e rotas internas só pelo próprio computador. Pela rede, apenas /api/v1 (com chave)."""

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            client = scope.get("client")
            host = client[0] if client else None
            if host not in LOOPBACK and not scope.get("path", "").startswith("/api/v1/"):
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                    return
                body = json.dumps({"detail": "Pela rede, só a API /api/v1 (com chave) está disponível. "
                                             "A interface abre apenas no próprio computador."}).encode()
                await send({"type": "http.response.start", "status": 403,
                            "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
                await send({"type": "http.response.body", "body": body})
                return
        await self.inner(scope, receive, send)


app.add_middleware(LocalOnlyMiddleware)


def _lan_addresses() -> list[str]:
    ips = set()
    try:
        s_ = _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM)
        s_.connect(("10.255.255.255", 1))  # não envia nada; só descobre a interface de saída
        ips.add(s_.getsockname()[0])
        s_.close()
    except OSError:
        pass
    try:
        for info in _socket.getaddrinfo(_socket.gethostname(), None, _socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    return sorted(ip for ip in ips if not ip.startswith("127."))


@app.get("/api/integrations/info")
def integrations_info():
    host = os.getenv("VISIONCORE_HOST", "127.0.0.1")
    port = os.getenv("VISIONCORE_PORT", "8000")
    lan = host not in ("127.0.0.1", "localhost")
    return {"host": host, "port": port, "lan_enabled": lan,
            "base_urls": [f"http://{ip}:{port}" for ip in _lan_addresses()] if lan else [f"http://127.0.0.1:{port}"],
            "event_types": EVENT_TYPES}


def sensor_out(s_: Sensor) -> dict:
    ids = [int(x) for x in s_.camera_ids.split(",") if x.strip().isdigit()]
    return {"id": s_.id, "name": s_.name, "token": s_.token, "camera_ids": ids, "active": s_.active,
            "last_state": s_.last_state, "last_triggered_at": iso_utc(s_.last_triggered_at),
            "trigger_path": f"/api/v1/sensors/trigger/{s_.token}",
            "windows": {str(c): round(SENSOR_STATE.remaining(c), 1) for c in ids}}


@app.get("/api/sensors")
def list_sensors(db: DB):
    return [sensor_out(x) for x in db.query(Sensor).order_by(Sensor.id).all()]


@app.post("/api/sensors", status_code=201)
def create_sensor(payload: SensorIn, db: DB):
    sensor = Sensor(name=payload.name.strip(), token=_secrets.token_urlsafe(18),
                    camera_ids=",".join(str(i) for i in payload.camera_ids), active=payload.active)
    db.add(sensor)
    db.commit()
    db.refresh(sensor)
    return sensor_out(sensor)


@app.put("/api/sensors/{sensor_id}")
def update_sensor(sensor_id: int, payload: SensorIn, db: DB):
    sensor = db.get(Sensor, sensor_id)
    if not sensor:
        raise HTTPException(status_code=404, detail="Sensor não encontrado")
    sensor.name, sensor.active = payload.name.strip(), payload.active
    sensor.camera_ids = ",".join(str(i) for i in payload.camera_ids)
    db.commit()
    db.refresh(sensor)
    return sensor_out(sensor)


@app.post("/api/sensors/{sensor_id}/token")
def regenerate_sensor_token(sensor_id: int, db: DB):
    sensor = db.get(Sensor, sensor_id)
    if not sensor:
        raise HTTPException(status_code=404, detail="Sensor não encontrado")
    sensor.token = _secrets.token_urlsafe(18)
    db.commit()
    db.refresh(sensor)
    return sensor_out(sensor)


@app.delete("/api/sensors/{sensor_id}", status_code=204)
def delete_sensor(sensor_id: int, db: DB):
    sensor = db.get(Sensor, sensor_id)
    if sensor:
        db.delete(sensor)
        db.commit()


@app.post("/api/sensors/{sensor_id}/test")
def test_sensor(sensor_id: int):
    try:
        return fire_sensor(sensor_id, "pulse", "teste pela interface")
    except LookupError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@app.get("/api/sensors/events")
def sensor_events(db: DB, limit: int = 50):
    rows = db.query(SensorEvent).order_by(SensorEvent.id.desc()).limit(_limit(limit)).all()
    return [{"id": r.id, "sensor_id": r.sensor_id, "sensor": r.sensor_name, "state": r.state, "source": r.source,
             "created_at": iso_utc(r.created_at)} for r in rows]


@app.get("/api/apikeys")
def list_keys(db: DB):
    return [{"id": k.id, "name": k.name, "prefix": k.prefix, "revoked": k.revoked,
             "last_used_at": iso_utc(k.last_used_at), "created_at": iso_utc(k.created_at)}
            for k in db.query(ApiKey).order_by(ApiKey.id.desc()).all()]


@app.post("/api/apikeys", status_code=201)
def create_key(payload: NamedIn, db: DB):
    key = new_api_key()
    row = ApiKey(name=payload.name.strip(), prefix=key[:10], key_hash=hash_key(key))
    db.add(row)
    db.commit()
    # A chave completa só é mostrada agora; no banco fica apenas o hash.
    return {"id": row.id, "name": row.name, "key": key}


@app.delete("/api/apikeys/{key_id}")
def revoke_key(key_id: int, db: DB):
    row = db.get(ApiKey, key_id)
    if not row:
        raise HTTPException(status_code=404, detail="Chave não encontrada")
    row.revoked = True
    db.commit()
    return {"revoked": True}


def webhook_out(h: Webhook) -> dict:
    return {"id": h.id, "name": h.name, "url": h.url, "events": h.events.split(","), "secret": h.secret,
            "active": h.active, "last_status": h.last_status, "last_at": iso_utc(h.last_at)}


def _check_url(url: str):
    if not url.lower().startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="A URL do webhook deve começar com http:// ou https://")


@app.get("/api/webhooks")
def list_webhooks(db: DB):
    return [webhook_out(h) for h in db.query(Webhook).order_by(Webhook.id).all()]


@app.post("/api/webhooks", status_code=201)
def create_webhook(payload: WebhookIn, db: DB):
    _check_url(payload.url)
    hook = Webhook(name=payload.name.strip(), url=payload.url.strip(), events=",".join(payload.events),
                   secret=_secrets.token_hex(24), active=payload.active)
    db.add(hook)
    db.commit()
    db.refresh(hook)
    return webhook_out(hook)


@app.put("/api/webhooks/{hook_id}")
def update_webhook(hook_id: int, payload: WebhookIn, db: DB):
    hook = db.get(Webhook, hook_id)
    if not hook:
        raise HTTPException(status_code=404, detail="Webhook não encontrado")
    _check_url(payload.url)
    hook.name, hook.url, hook.active = payload.name.strip(), payload.url.strip(), payload.active
    hook.events = ",".join(payload.events)
    db.commit()
    db.refresh(hook)
    return webhook_out(hook)


@app.delete("/api/webhooks/{hook_id}", status_code=204)
def delete_webhook(hook_id: int, db: DB):
    hook = db.get(Webhook, hook_id)
    if hook:
        db.delete(hook)
        db.commit()


@app.post("/api/webhooks/{hook_id}/test")
def test_webhook(hook_id: int, db: DB):
    hook = db.get(Webhook, hook_id)
    if not hook:
        raise HTTPException(status_code=404, detail="Webhook não encontrado")
    sample = {"id": 0, "camera_id": 0, "camera": "Teste", "plate": "ABC1D23", "format": "mercosul",
              "confidence": 0.93, "access_status": "authorized", "alert": False,
              "created_at": datetime.now(timezone.utc).isoformat(), "status": "pending", "test": True}
    try:
        status = WEBHOOKS.send_now(hook.id, hook.url, hook.secret, "test", sample)
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=f"O outro sistema não confirmou o recebimento: {exc}")
    return {"ok": True, "status": status}


# ------------------------------------------------------------------ testar leitura / reprocessar
import cv2 as _cv2
import numpy as _np
from collections import OrderedDict as _OrderedDict

_DEBUG_IMAGES: "_OrderedDict[str, bytes]" = _OrderedDict()
_OUTCOME_COLORS = {"registrada": (110, 230, 120), "mesmo": (110, 230, 120), "descartada": (90, 90, 235), "ignorada": (150, 150, 150)}


def _annotate(frame, camera: Camera, diag: list) -> str:
    """Desenha área e caixas no quadro e guarda em memória (as 20 últimas)."""
    img = frame.copy()
    h, w = img.shape[:2]
    roi = json.loads(camera.roi) if camera.roi else None
    if roi:
        pts = _np.array([[x * w, y * h] for x, y in roi], dtype=_np.int32)
        _cv2.polylines(img, [pts], True, (208, 232, 103), max(2, w // 600))
    thick = max(2, w // 700)
    for i, d in enumerate(diag, 1):
        x1, y1, x2, y2 = map(int, d["box"])
        color = next((c for k, c in _OUTCOME_COLORS.items() if d["outcome"].startswith(k)), (200, 200, 200))
        _cv2.rectangle(img, (x1, y1), (x2, y2), color, thick)
        label = f'{i}: {d.get("plate") or "?"}'
        scale = max(0.6, w / 2000)
        (tw, th), _ = _cv2.getTextSize(label, _cv2.FONT_HERSHEY_SIMPLEX, scale, thick)
        _cv2.rectangle(img, (x1, max(0, y1 - th - 10)), (x1 + tw + 8, y1), color, -1)
        _cv2.putText(img, label, (x1 + 4, y1 - 5), _cv2.FONT_HERSHEY_SIMPLEX, scale, (20, 20, 20), thick)
    for d in diag:  # recorte ampliado de cada placa, para conferir a leitura de olho
        x1, y1, x2, y2 = map(int, d["box"])
        bw, bh = x2 - x1, y2 - y1
        crop = frame[max(0, y1 - bh // 3):min(h, y2 + bh // 3), max(0, x1 - bw // 8):min(w, x2 + bw // 8)]
        if crop.size:
            scale = 70 / max(1, crop.shape[0])
            crop = _cv2.resize(crop, None, fx=scale, fy=scale, interpolation=_cv2.INTER_CUBIC)
            ok_c, buf_c = _cv2.imencode(".jpg", crop, [_cv2.IMWRITE_JPEG_QUALITY, 90])
            ck = _secrets.token_hex(8)
            _DEBUG_IMAGES[ck] = buf_c.tobytes()
            d["crop_url"] = f"/api/debug/{ck}.jpg"
    if w > 1600:
        img = _cv2.resize(img, (1600, int(h * 1600 / w)), interpolation=_cv2.INTER_AREA)
    ok, buf = _cv2.imencode(".jpg", img, [_cv2.IMWRITE_JPEG_QUALITY, 85])
    key = _secrets.token_hex(8)
    _DEBUG_IMAGES[key] = buf.tobytes()
    while len(_DEBUG_IMAGES) > 120:
        _DEBUG_IMAGES.popitem(last=False)
    return key


def _reading_hint(camera: Camera, diag: list, frame_w: int) -> str:
    zoom = camera.analysis_zoom or 1.0
    if not diag:
        return ("Nenhuma placa encontrada na área. Se há um veículo e a placa aparece pequena na imagem, "
                f"aumente o zoom para leitura (agora {zoom:g}×) ou, melhor, o zoom óptico da câmera.")
    heights = [d["height_px"] for d in diag if d.get("height_px")]
    small = min(heights) if heights else 0
    if small and small < 22:
        return (f"A placa ocupa só {small} px de altura na imagem ({frame_w} px de largura). Abaixo de ~22 px a "
                "leitura fica difícil: aproxime pelo zoom óptico da câmera"
                + ("" if camera.native_resolution else " e ative a resolução nativa") + ".")
    return ""


@app.post("/api/cameras/{camera_id}/process")
def process_now(camera_id: int, db: DB):
    camera = get_camera(db, camera_id)
    if "plate" not in (camera.detection_types or ""):
        raise HTTPException(status_code=400, detail="Esta câmera não está com \"Placas\" marcado em Área de detecção.")
    try:
        result = WORKER.analyze_now(db, camera)
    except CaptureError as exc:
        raise HTTPException(status_code=502, detail=f"Não foi possível capturar imagem: {exc}")
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    frame, diag = result["frame"], result["diag"]
    key = _annotate(frame, camera, diag)
    return {"image_url": f"/api/debug/{key}.jpg", "frame_size": [frame.shape[1], frame.shape[0]],
            "zoom": camera.analysis_zoom, "native_resolution": bool(camera.native_resolution),
            "results": diag, "created": result["created"], "hint": _reading_hint(camera, diag, frame.shape[1])}


@app.get("/api/debug/{key}.jpg")
def debug_image(key: str):
    data = _DEBUG_IMAGES.get(key)
    if data is None:
        raise HTTPException(status_code=404, detail="Imagem expirada; teste de novo.")
    return Response(content=data, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.post("/api/plates/{event_id}/reprocess")
def reprocess_plate(event_id: int, db: DB):
    """Refaz detecção e leitura no quadro guardado, com o zoom atual da câmera."""
    from .analysis import load_learned
    from .vision.roi import Region, iou, parse_roi
    event = _event(db, event_id)
    frame = read_image(event.frame_path)
    if frame is None:
        raise HTTPException(status_code=404, detail="Quadro original não está mais disponível.")
    camera = db.get(Camera, event.camera_id)
    zoom = camera.analysis_zoom if camera else 1.0
    region = Region(frame, parse_roi(camera.roi) if camera else None)
    try:
        detections = ENGINE.detect_plates(region.masked, None, zoom=zoom)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    old_box = json.loads(event.bbox)
    learned = load_learned(db)
    candidates = []
    for det in detections:
        box = region.to_frame(det["box"])
        crop = crop_box(frame, box)
        if crop.size == 0:
            continue
        reading = ENGINE.recognize(crop, learned, strict=False)
        valid = reading["format"] != "invalida"
        candidates.append((iou(box, old_box) >= 0.2, valid, reading["confidence"], box, crop, reading))
    if not candidates:
        return {"found": False, "message": f"Nenhuma placa encontrada no quadro com zoom {zoom:g}×.",
                "event": plate_out(event)}
    candidates.sort(key=lambda c: (c[0], c[1], c[2]), reverse=True)
    _, valid, _, box, crop, reading = candidates[0]
    event.bbox = json.dumps([round(v, 1) for v in box])
    save_jpeg(event.crop_path, crop)
    save_jpeg(event.processed_path, reading["processed"])
    event.plate, event.raw_text, event.ocr_window = reading["plate"], reading["raw_text"][:80], reading["window"][:16]
    event.plate_format, event.confidence = reading["format"], reading["confidence"]
    apply_access(db, event)
    db.commit()
    db.refresh(event)
    return {"found": True, "message": f"Reprocessada com zoom {zoom:g}×: {reading['plate'] or '?'} ({reading['format']}).",
            "candidates": len(candidates), "event": plate_out(event)}


app.mount("/api/v1", api_v1)

app.mount("/", StaticFiles(directory=ROOT / "static", html=True), name="static")
