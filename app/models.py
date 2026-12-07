from datetime import date, datetime, timezone

from sqlalchemy import Boolean, Date, DateTime, Float, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Camera(Base):
    __tablename__ = "cameras"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    location: Mapped[str] = mapped_column(String(160), default="")
    rtsp_url: Mapped[str] = mapped_column(Text, nullable=False)
    # Polígono em coordenadas normalizadas (0–1), JSON: [[x, y], ...]. Nulo = imagem inteira.
    roi: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Lista separada por vírgula: plate, vehicle, person, text
    detection_types: Mapped[str] = mapped_column(String(80), nullable=False, default="plate")
    analysis_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # Gera alerta quando uma placa não autorizada/bloqueada é lida nesta câmera
    alert_unauthorized: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # Placa repetida: segundos sem ver a placa para considerar que o veículo saiu, e
    # intervalo para registrar de novo um veículo que continua parado (0 = não registrar de novo).
    plate_absence_s: Mapped[int] = mapped_column(Integer, nullable=False, default=30)
    plate_repeat_s: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Disparo da leitura: continuous (a cada intervalo) | sensor (sensor externo) | motion (movimento na área)
    trigger_mode: Mapped[str] = mapped_column(String(12), nullable=False, default="continuous")
    trigger_window_s: Mapped[int] = mapped_column(Integer, nullable=False, default=10)
    motion_threshold: Mapped[float] = mapped_column(Float, nullable=False, default=0.02)
    # Validação rigorosa das placas (7 caracteres no padrão LLL-NNNN / LLLNLNN, no máximo 1 correção)
    plate_strict: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # Câmeras com placas pequenas (traseiras, distantes): amplia a área antes de procurar placas
    analysis_zoom: Mapped[float] = mapped_column(Float, nullable=False, default=1.0)
    # Usa a resolução nativa da câmera na leitura (em vez de limitar a 1920 px de largura)
    native_resolution: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class OCREvent(Base):
    """Texto livre reconhecido (modo "texto")."""
    __tablename__ = "ocr_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    camera_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    camera_name: Mapped[str] = mapped_column(String(120), nullable=False)
    recognized_text: Mapped[str] = mapped_column(Text, nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, index=True)


class ObjectEvent(Base):
    """Pessoas e veículos detectados dentro da área."""
    __tablename__ = "object_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    camera_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    camera_name: Mapped[str] = mapped_column(String(120), nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)  # person | vehicle
    labels: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    count: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    confidence: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, index=True)


class PlateEvent(Base):
    """Uma leitura de placa (LPR). Também é a unidade de revisão do Treinamento."""
    __tablename__ = "plate_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    camera_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    camera_name: Mapped[str] = mapped_column(String(120), nullable=False)
    plate: Mapped[str] = mapped_column(String(16), nullable=False, default="", index=True)
    raw_text: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    ocr_window: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    plate_format: Mapped[str] = mapped_column(String(16), nullable=False, default="invalida")
    confidence: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    det_confidence: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    detector: Mapped[str] = mapped_column(String(16), nullable=False, default="opencv")
    # Caixa da placa no quadro, em pixels: [x1, y1, x2, y2]
    bbox: Mapped[str] = mapped_column(Text, nullable=False)
    frame_w: Mapped[int] = mapped_column(Integer, nullable=False)
    frame_h: Mapped[int] = mapped_column(Integer, nullable=False)
    frame_path: Mapped[str] = mapped_column(Text, nullable=False)
    crop_path: Mapped[str] = mapped_column(Text, nullable=False)
    processed_path: Mapped[str] = mapped_column(Text, nullable=False)
    # pending | confirmed | corrected | false_positive
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending", index=True)
    corrected_text: Mapped[str | None] = mapped_column(String(16), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Situação de acesso no momento da leitura:
    # authorized | not_authorized | blocked | expired | unknown (leitura fora do padrão)
    access_status: Mapped[str] = mapped_column(String(20), nullable=False, default="unknown", index=True)
    authorized_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    alert: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, index=True)
    alert_ack: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Permanência: última vez que a placa foi vista e quantas vezes, sem gerar novo registro
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sightings: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, index=True)


class AuthorizedPlate(Base):
    """Lista de acesso: placas liberadas ou bloqueadas."""
    __tablename__ = "authorized_plates"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    plate: Mapped[str] = mapped_column(String(8), nullable=False)
    # Forma Mercosul da placa: ABC1234 e ABC1C34 são o mesmo veículo
    canonical: Mapped[str] = mapped_column(String(8), nullable=False, unique=True, index=True)
    kind: Mapped[str] = mapped_column(String(10), nullable=False, default="allowed")  # allowed | blocked
    owner: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    unit: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    valid_from: Mapped[date | None] = mapped_column(Date, nullable=True)
    valid_until: Mapped[date | None] = mapped_column(Date, nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)


class CharCorrection(Base):
    """Confusões de caractere aprendidas com as correções feitas no Treinamento."""
    __tablename__ = "char_corrections"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    position_kind: Mapped[str] = mapped_column(String(10), nullable=False)  # letter | digit
    read_char: Mapped[str] = mapped_column(String(1), nullable=False)
    true_char: Mapped[str] = mapped_column(String(1), nullable=False)
    count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class AppSetting(Base):
    """Configurações alteradas pela interface (tela Sistema)."""
    __tablename__ = "app_settings"
    key: Mapped[str] = mapped_column(String(60), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False, default="")


class Sensor(Base):
    """Sensor externo (laço indutivo, barreira, botoeira, alarme da câmera) que dispara a leitura."""
    __tablename__ = "sensors"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    token: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    camera_ids: Mapped[str] = mapped_column(String(400), nullable=False, default="")
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    last_state: Mapped[str | None] = mapped_column(String(10), nullable=True)
    last_triggered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class SensorEvent(Base):
    __tablename__ = "sensor_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    sensor_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    sensor_name: Mapped[str] = mapped_column(String(120), nullable=False)
    state: Mapped[str] = mapped_column(String(10), nullable=False)
    source: Mapped[str] = mapped_column(String(60), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, index=True)


class ApiKey(Base):
    __tablename__ = "api_keys"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    prefix: Mapped[str] = mapped_column(String(12), nullable=False)
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    revoked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class Webhook(Base):
    """URL de outro sistema notificada quando algo acontece (placa lida, alerta, sensor)."""
    __tablename__ = "webhooks"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    events: Mapped[str] = mapped_column(String(200), nullable=False, default="plate.read,plate.alert")
    secret: Mapped[str] = mapped_column(String(64), nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    last_status: Mapped[str | None] = mapped_column(String(200), nullable=True)
    last_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
