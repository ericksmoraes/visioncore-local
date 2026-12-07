"""Sensores, chaves de API e webhooks."""
import hashlib
import hmac
import json
import logging
import queue
import secrets
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

from .database import SessionLocal
from .models import ApiKey, Sensor, SensorEvent, Webhook

log = logging.getLogger("visioncore.integrations")
EVENT_TYPES = {"plate.read": "Placa lida", "plate.alert": "Alerta de placa não autorizada",
               "sensor.triggered": "Sensor acionado"}
MAX_LEVEL_SECONDS = 300  # sensor "ligado" sem "desligado" expira em 5 min (cabo rompido, falha do dispositivo)


# ---------------- chaves de API ----------------
def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def new_api_key() -> str:
    return "vc_" + secrets.token_urlsafe(30)


def check_api_key(key: str | None) -> ApiKey | None:
    if not key:
        return None
    db = SessionLocal()
    try:
        row = db.query(ApiKey).filter(ApiKey.key_hash == hash_key(key.strip()), ApiKey.revoked.is_(False)).first()
        if row:
            row.last_used_at = datetime.now(timezone.utc)
            db.commit()
            db.refresh(row)
            db.expunge(row)
        return row
    finally:
        db.close()


# ---------------- sensores ----------------
class SensorState:
    """Janelas de disparo por câmera, consultadas pelo worker de análise."""

    def __init__(self):
        self._lock = threading.Lock()
        self._until: dict[int, float] = {}  # camera_id -> monotonic até quando analisar

    def trigger(self, camera_ids: list[int], state: str, window_s: dict[int, int]):
        now = time.monotonic()
        with self._lock:
            for cid in camera_ids:
                if state == "off":
                    # "Desligado": ainda analisa pela janela configurada (o veículo pode estar saindo do laço)
                    self._until[cid] = now + window_s.get(cid, 10)
                elif state == "on":
                    self._until[cid] = now + MAX_LEVEL_SECONDS
                else:  # pulse
                    self._until[cid] = max(self._until.get(cid, 0), now + window_s.get(cid, 10))

    def extend(self, camera_id: int, seconds: float):
        with self._lock:
            self._until[camera_id] = max(self._until.get(camera_id, 0), time.monotonic() + seconds)

    def active(self, camera_id: int) -> bool:
        with self._lock:
            return self._until.get(camera_id, 0) > time.monotonic()

    def remaining(self, camera_id: int) -> float:
        with self._lock:
            return max(0.0, self._until.get(camera_id, 0) - time.monotonic())


SENSOR_STATE = SensorState()


def fire_sensor(sensor_id: int, state: str, source: str) -> dict:
    """Registra o acionamento e abre a janela de leitura nas câmeras ligadas ao sensor."""
    from .models import Camera
    if state not in ("on", "off", "pulse"):
        raise ValueError("state deve ser on, off ou pulse")
    db = SessionLocal()
    try:
        sensor = db.get(Sensor, sensor_id)
        if sensor is None or not sensor.active:
            raise LookupError("Sensor não encontrado ou desativado.")
        ids = [int(x) for x in sensor.camera_ids.split(",") if x.strip().isdigit()]
        cams = db.query(Camera).filter(Camera.id.in_(ids)).all() if ids else []
        SENSOR_STATE.trigger([c.id for c in cams], state, {c.id: c.trigger_window_s for c in cams})
        now = datetime.now(timezone.utc)
        sensor.last_state, sensor.last_triggered_at = state, now
        db.add(SensorEvent(sensor_id=sensor.id, sensor_name=sensor.name, state=state, source=source[:60], created_at=now))
        db.commit()
        payload = {"sensor_id": sensor.id, "sensor": sensor.name, "state": state,
                   "camera_ids": [c.id for c in cams], "created_at": now.isoformat()}
    finally:
        db.close()
    WEBHOOKS.emit("sensor.triggered", payload)
    return payload


# ---------------- webhooks ----------------
class WebhookDispatcher:
    """Fila em segundo plano: a análise nunca espera o outro sistema responder."""

    def __init__(self):
        self._queue: queue.Queue = queue.Queue(maxsize=1000)
        threading.Thread(target=self._loop, name="visioncore-webhooks", daemon=True).start()

    def emit(self, event: str, data: dict):
        db = SessionLocal()
        try:
            hooks = [(h.id, h.url, h.secret) for h in db.query(Webhook).filter(Webhook.active.is_(True)).all()
                     if event in h.events.split(",")]
        finally:
            db.close()
        for hook in hooks:
            try:
                self._queue.put_nowait((hook, event, data))
            except queue.Full:
                log.warning("Fila de webhooks cheia; evento %s descartado", event)

    def send_now(self, hook_id: int, url: str, secret: str, event: str, data: dict) -> str:
        body = json.dumps({"event": event, "sent_at": datetime.now(timezone.utc).isoformat(), "data": data},
                          ensure_ascii=False, default=str).encode("utf-8")
        signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "Content-Type": "application/json", "User-Agent": "VisionCore-Webhook/1",
            "X-VisionCore-Event": event, "X-VisionCore-Signature": f"sha256={signature}"})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                status = f"HTTP {resp.status}"
                ok = 200 <= resp.status < 300
        except urllib.error.HTTPError as exc:
            status, ok = f"HTTP {exc.code}", False
        except (urllib.error.URLError, OSError, ValueError) as exc:
            status, ok = f"Falha: {getattr(exc, 'reason', exc)}"[:200], False
        self._record(hook_id, status)
        if not ok:
            raise RuntimeError(status)
        return status

    def _record(self, hook_id: int, status: str):
        db = SessionLocal()
        try:
            hook = db.get(Webhook, hook_id)
            if hook:
                hook.last_status, hook.last_at = status, datetime.now(timezone.utc)
                db.commit()
        finally:
            db.close()

    def _loop(self):
        while True:
            (hook_id, url, secret), event, data = self._queue.get()
            for attempt, wait in enumerate((0, 2, 10)):  # 3 tentativas
                if wait:
                    time.sleep(wait)
                try:
                    self.send_now(hook_id, url, secret, event, data)
                    break
                except RuntimeError as exc:
                    if attempt == 2:
                        log.warning("Webhook %s falhou após 3 tentativas: %s", hook_id, exc)


WEBHOOKS = WebhookDispatcher()
