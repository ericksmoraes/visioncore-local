"""Worker de análise.

A cada ~0,5 s decide, para cada câmera, se é hora de analisar, conforme o modo de disparo:
  - continuous: a cada "intervalo" (configurado ao iniciar a análise);
  - sensor:     só enquanto um sensor externo ligado a ela estiver acionado (e na janela após o pulso);
  - motion:     só quando há movimento dentro da área (comparação leve entre quadros da prévia).
Durante uma janela de disparo, analisa a cada BURST_INTERVAL segundos.

Placas são acompanhadas por presença: enquanto a mesma placa continua no mesmo lugar (ou é lida de
novo com o mesmo texto), é o mesmo veículo. Atualiza "visto por último" sem novo registro e sem
rodar o OCR de novo quando a leitura já é boa.
"""
import json
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import cv2
import numpy as np

from .access import apply_access
from .database import SessionLocal
from .hub import HUBS
from .integrations import SENSOR_STATE, WEBHOOKS
from .media import CaptureError, decode_jpeg, save_jpeg
from .models import Camera, CharCorrection, ObjectEvent, OCREvent, PlateEvent
from .vision.engine import ENGINE, crop_box
from .vision.plates import clean as clean_text, display_plate, edit_distance
from .vision.roi import Region, iou, parse_roi
from .vision.signature import CHANGED_BELOW, signature, similarity

OBJECT_COOLDOWN = timedelta(seconds=30)
TEXT_COOLDOWN = timedelta(seconds=60)
MIN_PLATE_OCR_CONF = 0.30         # modo flexível
MIN_PLATE_OCR_CONF_STRICT = 0.50  # modo rigoroso
FALSE_POSITIVE_IOU = 0.5
TRACK_IOU = 0.3           # mesma posição na imagem = mesmo veículo
GOOD_READING = 0.75       # leitura válida acima disso: não roda OCR de novo para o mesmo veículo
BURST_INTERVAL = 1.0      # s entre análises durante disparo por sensor/movimento
TICK = 0.5
REVERIFY_S = 5.0         # mesmo com o veículo parado, relê a placa a cada 5 s
SKIP_MAX_GAP_S = 3.0     # só pula a leitura se a placa foi vista há no máximo 3 s
STALL_S = 60.0           # sem completar um ciclo por 60 s: análise considerada travada


def load_learned(db) -> dict:
    """Confusões aprendidas: usa a correção mais frequente com pelo menos 2 ocorrências."""
    best: dict[tuple[str, str], tuple[str, int]] = {}
    for row in db.query(CharCorrection).filter(CharCorrection.count >= 2).all():
        key = (row.position_kind, row.read_char)
        if key not in best or row.count > best[key][1]:
            best[key] = (row.true_char, row.count)
    return {key: value[0] for key, value in best.items()}


def grab_frame(camera: Camera):
    """Quadro completo recente da conexão compartilhada da câmera."""
    frame = decode_jpeg(HUBS.for_camera(camera).latest(max_age=1.5, timeout=20.0))
    if frame is None:
        raise CaptureError("Imagem recebida da câmera está corrompida.")
    return frame


def grab_preview(camera: Camera):
    """Quadro de prévia (leve) para o detector de movimento; None se ainda não há imagem."""
    hub = HUBS.for_camera(camera)
    frame = hub.preview.frame
    return decode_jpeg(frame) if frame is not None else None


def plate_out_payload(e: PlateEvent) -> dict:
    return {"id": e.id, "camera_id": e.camera_id, "camera": e.camera_name, "plate": e.corrected_text or e.plate,
            "plate_display": display_plate(e.corrected_text or e.plate),
            "format": e.plate_format, "confidence": round(e.confidence, 3), "access_status": e.access_status,
            "alert": e.alert, "created_at": e.created_at.isoformat(), "status": e.status}


@dataclass
class Track:
    event_id: int
    plate: str
    valid: bool
    conf: float
    bbox: list
    first_seen: float
    last_seen: float
    registered_at: float
    sightings: int = 1
    last_ocr: float = 0.0
    last_cycle: int = 0
    sig: object = None


class MotionDetector:
    """Diferença entre quadros reduzidos, só dentro da área. Barato o bastante para rodar a cada 0,5 s."""

    def __init__(self):
        self._prev: dict[int, np.ndarray] = {}

    def check(self, camera_id: int, frame: np.ndarray, roi, threshold: float) -> float:
        small = cv2.resize(frame, (160, max(1, int(160 * frame.shape[0] / frame.shape[1]))))
        gray = cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), (5, 5), 0)
        mask = None
        if roi:
            h, w = gray.shape
            mask = np.zeros_like(gray)
            cv2.fillPoly(mask, [np.array([[x * w, y * h] for x, y in roi], dtype=np.int32)], 255)
        prev = self._prev.get(camera_id)
        self._prev[camera_id] = gray
        if prev is None or prev.shape != gray.shape:
            return 0.0
        diff = cv2.threshold(cv2.absdiff(gray, prev), 25, 255, cv2.THRESH_BINARY)[1]
        if mask is not None:
            area = max(1, int(np.count_nonzero(mask)))
            changed = np.count_nonzero(cv2.bitwise_and(diff, mask))
        else:
            area, changed = diff.size, np.count_nonzero(diff)
        return changed / area


class AnalysisWorker:
    def __init__(self):
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.interval = 5
        self.last_error: str | None = None
        self.phase = "parado"
        self.last_cycle_seconds: float | None = None
        self.last_cycle_at: datetime | None = None
        self._recent: dict[tuple, datetime] = {}
        self._tracks: dict[int, list[Track]] = {}
        self._last_run: dict[int, float] = {}
        self._motion = MotionDetector()
        self.camera_info: dict[int, dict] = {}
        self.ocr_skipped = 0
        self._cycle: dict[int, int] = {}
        self._proc_lock = threading.RLock()
        self.last_tick: float | None = None

    # ---------- controle ----------
    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, interval: int) -> str:
        with self._lock:
            self.interval = interval
            if self.running and not self._stop.is_set():
                return "Análise já estava ativa; intervalo atualizado."
            if self.running:
                self._thread.join(timeout=20)
                if self.running:
                    raise RuntimeError("A análise anterior ainda está finalizando. Tente novamente em alguns segundos.")
            self._stop = threading.Event()
            self.last_error = None
            self._last_run.clear()
            self._thread = threading.Thread(target=self._run, args=(self._stop,), name="visioncore-analysis", daemon=True)
            self._thread.start()
            return "Análise iniciada."

    def stop(self) -> None:
        with self._lock:
            self._stop.set()
            self.phase = "parando"

    def status(self) -> dict:
        stopping = self.running and self._stop.is_set()
        stalled = bool(self.running and not stopping and self.last_tick and time.monotonic() - self.last_tick > STALL_S)
        return {
            "stalled": stalled,
            "stalled_for": round(time.monotonic() - self.last_tick) if stalled else 0,
            "running": self.running and not stopping, "stopping": stopping, "interval": self.interval,
            "phase": self.phase if self.running else "parado", "last_error": self.last_error,
            "last_cycle_seconds": self.last_cycle_seconds,
            "last_cycle_at": self.last_cycle_at.isoformat() if self.last_cycle_at else None,
            "ocr_skipped": self.ocr_skipped,
            "cameras": {str(k): v for k, v in self.camera_info.items()},
            "engine": ENGINE.info(),
        }

    # ---------- agendamento ----------
    def _due(self, camera: Camera, now: float) -> bool:
        last = self._last_run.get(camera.id, 0.0)
        mode = camera.trigger_mode or "continuous"
        info = self.camera_info.setdefault(camera.id, {})
        info["mode"] = mode
        if mode == "sensor":
            active = SENSOR_STATE.active(camera.id)
            info.update(waiting=not active, trigger_remaining=round(SENSOR_STATE.remaining(camera.id), 1))
            HUBS.for_camera(camera).touch()  # mantém conectada: imagem pronta no disparo
            return active and now - last >= BURST_INTERVAL
        if mode == "motion":
            frame = grab_preview(camera)
            if frame is not None:
                level = self._motion.check(camera.id, frame, parse_roi(camera.roi), camera.motion_threshold)
                info["motion"] = round(level, 4)
                if level >= camera.motion_threshold:
                    SENSOR_STATE.extend(camera.id, camera.trigger_window_s)
            active = SENSOR_STATE.active(camera.id)
            info.update(waiting=not active, trigger_remaining=round(SENSOR_STATE.remaining(camera.id), 1))
            return active and now - last >= BURST_INTERVAL
        info["waiting"] = False
        return now - last >= max(1, int(self.interval))

    def _run(self, stop: threading.Event):
        while not stop.is_set():
            tick_start = time.monotonic()
            self.last_tick = tick_start
            db = None
            try:
                db = SessionLocal()
                cameras = (db.query(Camera).filter(Camera.analysis_enabled.is_(True))
                           .order_by(Camera.id.asc()).all())
                learned = None
                analysed = 0
                for camera in cameras:
                    if stop.is_set():
                        break
                    try:
                        if not self._due(camera, time.monotonic()):
                            continue
                        if learned is None:
                            learned = load_learned(db)
                        self._last_run[camera.id] = time.monotonic()
                        self.phase = f"analisando {camera.name}"
                        started = time.monotonic()
                        self._cycle[camera.id] = self._cycle.get(camera.id, 0) + 1
                        info = self.camera_info.setdefault(camera.id, {})
                        info["last_analysis_at"] = datetime.now(timezone.utc).isoformat()
                        info["analyses"] = info.get("analyses", 0) + 1
                        with self._proc_lock:
                            new_events = self._process_camera(db, camera, learned)
                        db.commit()
                        for event in new_events:
                            db.refresh(event)
                            payload = plate_out_payload(event)
                            WEBHOOKS.emit("plate.read", payload)
                            if event.alert:
                                WEBHOOKS.emit("plate.alert", payload)
                        analysed += 1
                        self.last_cycle_seconds = round(time.monotonic() - started, 2)
                        self.last_cycle_at = datetime.now(timezone.utc)
                    except CaptureError as exc:
                        db.rollback()
                        self.last_error = f"{camera.name}: {exc}"
                    except Exception as exc:
                        db.rollback()
                        self.last_error = f"{camera.name}: {str(exc)[:280]}"
                self._prune()
                if not analysed:
                    self.phase = "aguardando disparo ou próximo ciclo"
            except Exception as exc:
                self.last_error = str(exc)[:300]
            finally:
                if db is not None:
                    db.close()
            wait_for = TICK - (time.monotonic() - tick_start)
            if wait_for > 0:
                stop.wait(wait_for)
        self.phase = "parado"

    def _seen_recently(self, key: tuple, window: timedelta, now: datetime) -> bool:
        previous = self._recent.get(key)
        if previous and now - previous < window:
            return True
        self._recent[key] = now
        return False

    def _prune(self):
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=10)
        self._recent = {k: v for k, v in self._recent.items() if v >= cutoff}

    # ---------- análise ----------
    def _process_camera(self, db, camera: Camera, learned: dict, frame=None, force: bool = False,
                        diag: list | None = None) -> list[PlateEvent]:
        types = {t for t in (camera.detection_types or "").split(",") if t}
        if not types:
            return []
        if frame is None:
            self.phase = f"capturando {camera.name}"
            frame = grab_frame(camera)
        region = Region(frame, parse_roi(camera.roi))
        now = datetime.now(timezone.utc)

        objects = []
        if types & {"vehicle", "person"} or ("plate" in types and ENGINE.plate_model_path is None):
            objects = [o for o in ENGINE.detect_objects(region.masked) if region.contains(o["box"])]
            if ENGINE._object_error and types & {"vehicle", "person"}:
                self.last_error = ENGINE._object_error

        for kind in ("vehicle", "person"):
            if kind not in types:
                continue
            found = [o for o in objects if o["kind"] == kind]
            if found and not self._seen_recently((camera.id, "obj", kind), OBJECT_COOLDOWN, now):
                db.add(ObjectEvent(camera_id=camera.id, camera_name=camera.name, kind=kind,
                                   labels=", ".join(sorted({o["label"] for o in found})), count=len(found),
                                   confidence=max(o["conf"] for o in found), created_at=now))

        new_events = []
        if "plate" in types:
            new_events = self._process_plates(db, camera, frame, region, objects, learned, now, force, diag)

        if "text" in types:
            for text, conf in ENGINE.read_text(region.masked):
                if not self._seen_recently((camera.id, "txt", text.casefold()), TEXT_COOLDOWN, now):
                    db.add(OCREvent(camera_id=camera.id, camera_name=camera.name,
                                    recognized_text=text, confidence=conf, created_at=now))
        return new_events

    def _active_tracks(self, camera: Camera, mono: float) -> list[Track]:
        absence = max(5, camera.plate_absence_s or 30)
        tracks = [t for t in self._tracks.get(camera.id, []) if mono - t.last_seen <= absence]
        self._tracks[camera.id] = tracks
        self.camera_info.setdefault(camera.id, {})["present"] = [display_plate(t.plate) for t in tracks if t.valid]
        return tracks

    def _match(self, tracks: list[Track], box, plate: str | None) -> Track | None:
        best, best_iou = None, TRACK_IOU
        for t in tracks:
            overlap = iou(box, t.bbox)
            if overlap >= best_iou:
                best, best_iou = t, overlap
        if best is None and plate:
            for t in tracks:
                if t.valid and len(t.plate) == len(plate) and edit_distance(t.plate, plate) <= 1:
                    return t
        return best

    def analyze_now(self, db, camera: Camera) -> dict:
        """Captura a imagem atual e processa na hora (botão "Testar leitura agora").

        Força a leitura mesmo de placas já presentes; o resultado é registrado normalmente
        (a mesma placa já presente só atualiza a presença).
        """
        frame = grab_frame(camera)
        diag: list = []
        with self._proc_lock:
            learned = load_learned(db)
            self._cycle[camera.id] = self._cycle.get(camera.id, 0) + 1
            created = self._process_camera(db, camera, learned, frame=frame, force=True, diag=diag)
            db.commit()
            for event in created:
                db.refresh(event)
                payload = plate_out_payload(event)
                WEBHOOKS.emit("plate.read", payload)
                if event.alert:
                    WEBHOOKS.emit("plate.alert", payload)
        return {"frame": frame, "diag": diag, "created": [e.id for e in created]}

    def _count(self, camera: Camera, key: str, n: int = 1):
        info = self.camera_info.setdefault(camera.id, {})
        info[key] = info.get(key, 0) + n

    def _process_plates(self, db, camera, frame, region, objects, learned, now, force: bool = False,
                        diag: list | None = None) -> list[PlateEvent]:
        vehicle_boxes = [o["box"] for o in objects if o["kind"] == "vehicle"] or None
        detections = ENGINE.detect_plates(region.masked, vehicle_boxes, zoom=camera.analysis_zoom or 1.0)
        note = (lambda box, outcome, reading=None, detector=None, conf=None: diag.append({
            "box": [round(v, 1) for v in box], "outcome": outcome, "detector": detector, "det_conf": conf,
            "raw_text": (reading or {}).get("raw_text"), "plate": (reading or {}).get("plate"),
            "format": (reading or {}).get("format"), "ocr_conf": (reading or {}).get("confidence"),
            "band": (reading or {}).get("band"), "height_px": round(box[3] - box[1]),
        })) if diag is not None else (lambda *a, **k: None)
        mono = time.monotonic()
        cycle = self._cycle.get(camera.id, 0)
        tracks = self._active_tracks(camera, mono)
        if not detections:
            return []
        repeat = camera.plate_repeat_s or 0
        # "Não é placa": região + texto. Uma placa válida DIFERENTE no mesmo lugar não é ignorada.
        false_positives = [(json.loads(bbox), clean_text(corr or plate)) for bbox, plate, corr in
                           db.query(PlateEvent.bbox, PlateEvent.plate, PlateEvent.corrected_text)
                           .filter(PlateEvent.camera_id == camera.id, PlateEvent.status == "false_positive")
                           .order_by(PlateEvent.id.desc()).limit(300)]
        frame_rel = None
        stamp = now.strftime("%Y%m%d")
        created = []
        for det in detections:
            if not region.contains(det["box"]):
                continue
            box = region.to_frame(det["box"])
            crop = crop_box(frame, box)
            if crop.size == 0:
                continue
            sig = signature(crop)
            track = self._match(tracks, box, None)
            needs_repeat = track is not None and repeat > 0 and mono - track.registered_at >= repeat
            # Só pula a leitura se: mesma posição, vista SEM interrupção (na análise anterior),
            # vista há no máximo SKIP_MAX_GAP_S, leitura boa, relida há menos de REVERIFY_S e imagem igual.
            if (not force and track and track.valid and track.conf >= GOOD_READING and not needs_repeat
                    and track.last_cycle == cycle - 1 and mono - track.last_seen <= SKIP_MAX_GAP_S
                    and mono - track.last_ocr < REVERIFY_S
                    and similarity(sig, track.sig) >= CHANGED_BELOW):
                self._seen(db, track, box, mono, now)
                track.last_cycle = cycle
                self.ocr_skipped += 1
                self._count(camera, "ocr_skipped")
                note(box, f"mesmo veículo ({display_plate(track.plate)}), leitura poupada", None, det["detector"], det["conf"])
                continue

            self.phase = f"lendo placa em {camera.name}"
            strict = bool(camera.plate_strict)
            reading = ENGINE.recognize(crop, learned, strict=strict)
            self._count(camera, "ocr_runs")
            valid = reading["format"] != "invalida" and not reading.get("reject")
            min_conf = MIN_PLATE_OCR_CONF_STRICT if strict else MIN_PLATE_OCR_CONF
            reason = None
            if strict and not valid:
                reason = reading.get("reject") or "fora do padrão"
            elif det["detector"] == "opencv" and not valid:
                reason = "fora do padrão"
            elif reading["confidence"] < min_conf:
                reason = f"confiança {round(reading['confidence'] * 100)}% abaixo de {round(min_conf * 100)}%"
            elif len(reading["plate"]) < 5:
                reason = "texto curto"
            if reason:
                self._discard(camera, reading, reason)
                note(box, f"descartada: {reason}", reading, det["detector"], det["conf"])
                continue
            if any(iou(box, fp_box) >= FALSE_POSITIVE_IOU and (not valid or (fp_text and edit_distance(fp_text, reading["plate"]) <= 1))
                   for fp_box, fp_text in false_positives):
                self._count(camera, "fp_ignored")
                note(box, "ignorada: marcada como \"não é placa\"", reading, det["detector"], det["conf"])
                continue

            same_text = self._match(tracks, [0, 0, 0, 0], reading["plate"]) if valid else None
            if same_text is not None:
                track = same_text  # mesmo texto (tolerando 1 caractere): mesmo veículo
            elif track is not None and valid and track.valid:
                # Mesmo lugar, outra placa válida: o veículo anterior saiu e chegou outro.
                tracks.remove(track)
                track = None
            needs_repeat = track is not None and repeat > 0 and mono - track.registered_at >= repeat

            if track is not None and not needs_repeat:
                self._seen(db, track, box, mono, now)
                track.last_ocr, track.last_cycle, track.sig = mono, cycle, sig
                better = (valid and not track.valid) or (valid == track.valid and reading["confidence"] > track.conf + 0.05)
                if better:
                    self._improve(db, track, reading, crop, valid)
                note(box, f"mesmo veículo ({display_plate(track.plate)}), presença atualizada", reading, det["detector"], det["conf"])
                continue

            if frame_rel is None:
                frame_rel = save_jpeg(f"plates/{stamp}/{uuid.uuid4().hex}_frame.jpg", frame, quality=88)
            base = f"plates/{stamp}/{uuid.uuid4().hex}"
            event = PlateEvent(
                camera_id=camera.id, camera_name=camera.name,
                plate=reading["plate"], raw_text=reading["raw_text"][:80], ocr_window=reading["window"][:16],
                plate_format=reading["format"], confidence=reading["confidence"], det_confidence=det["conf"],
                detector=det["detector"], bbox=json.dumps([round(v, 1) for v in box]),
                frame_w=frame.shape[1], frame_h=frame.shape[0], frame_path=frame_rel,
                crop_path=save_jpeg(f"{base}_crop.jpg", crop),
                processed_path=save_jpeg(f"{base}_plate.jpg", reading["processed"]),
                created_at=now, last_seen_at=now, sightings=1,
            )
            apply_access(db, event, camera)
            db.add(event)
            db.flush()
            created.append(event)
            self._count(camera, "new_events")
            note(box, "registrada", reading, det["detector"], det["conf"])
            if track is not None:
                tracks.remove(track)
            tracks.append(Track(event_id=event.id, plate=reading["plate"], valid=valid, conf=reading["confidence"],
                                bbox=box, first_seen=mono, last_seen=mono, registered_at=mono,
                                last_ocr=mono, last_cycle=cycle, sig=sig))
        return created

    def _discard(self, camera: Camera, reading: dict, reason: str):
        info = self.camera_info.setdefault(camera.id, {})
        info["discarded"] = info.get("discarded", 0) + 1
        info["last_discard"] = {"text": (reading.get("raw_text") or "")[:20], "reason": reason,
                                "at": datetime.now(timezone.utc).isoformat()}

    def _seen(self, db, track: Track, box, mono: float, now: datetime):
        track.last_seen, track.bbox = mono, box
        track.sightings += 1
        event = db.get(PlateEvent, track.event_id)
        if event is not None:
            event.last_seen_at = now
            event.sightings = track.sightings

    def _improve(self, db, track: Track, reading: dict, crop, valid: bool):
        event = db.get(PlateEvent, track.event_id)
        track.plate, track.valid, track.conf = reading["plate"], valid, reading["confidence"]
        if event is None or event.status != "pending":  # já revisada no Treinamento: não mexe
            return
        event.plate, event.raw_text, event.ocr_window = reading["plate"], reading["raw_text"][:80], reading["window"][:16]
        event.plate_format, event.confidence = reading["format"], reading["confidence"]
        save_jpeg(event.crop_path, crop)
        save_jpeg(event.processed_path, reading["processed"])
        apply_access(db, event)


WORKER = AnalysisWorker()
