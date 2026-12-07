from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

DetectionType = Literal["plate", "vehicle", "person", "text"]


class CameraCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    location: str = Field(default="", max_length=160)
    rtsp_url: str = Field(min_length=8, max_length=2048)


class CameraOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    location: str
    rtsp_url: str
    roi: list[list[float]] | None = None
    detection_types: list[str] = []
    analysis_enabled: bool = True
    alert_unauthorized: bool = True
    plate_absence_s: int = 30
    plate_repeat_s: int = 0
    trigger_mode: str = "continuous"
    trigger_window_s: int = 10
    motion_threshold: float = 0.02
    plate_strict: bool = True
    analysis_zoom: float = 1.0
    native_resolution: bool = False


class AnalysisSettings(BaseModel):
    roi: list[list[float]] | None = None
    detection_types: list[DetectionType] = Field(default_factory=lambda: ["plate"])
    enabled: bool = True
    alert_unauthorized: bool = True
    plate_absence_s: int = Field(default=30, ge=5, le=3600)
    plate_repeat_s: int = Field(default=0, ge=0, le=86400)
    trigger_mode: Literal["continuous", "sensor", "motion"] = "continuous"
    trigger_window_s: int = Field(default=10, ge=2, le=300)
    motion_threshold: float = Field(default=0.02, ge=0.002, le=0.5)
    plate_strict: bool = True
    analysis_zoom: float = Field(default=1.0, ge=1.0, le=4.0)
    native_resolution: bool = False


class PlateReview(BaseModel):
    action: Literal["confirm", "correct", "false_positive", "reset"]
    text: str | None = Field(default=None, max_length=16)
    bbox: list[float] | None = None


class RereadRequest(BaseModel):
    bbox: list[float] | None = None


class AuthorizedIn(BaseModel):
    plate: str = Field(min_length=7, max_length=8)
    kind: Literal["allowed", "blocked"] = "allowed"
    owner: str = Field(default="", max_length=120)
    unit: str = Field(default="", max_length=120)
    notes: str = Field(default="", max_length=1000)
    valid_from: date | None = None
    valid_until: date | None = None
    active: bool = True


class AuthorizedImport(BaseModel):
    csv: str = Field(max_length=2_000_000)


class SensorIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    camera_ids: list[int] = []
    active: bool = True


class NamedIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)


class WebhookIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    url: str = Field(min_length=8, max_length=2000)
    events: list[Literal["plate.read", "plate.alert", "sensor.triggered"]] = ["plate.read", "plate.alert"]
    active: bool = True
