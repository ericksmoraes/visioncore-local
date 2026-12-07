"""Captura de quadros via FFmpeg e armazenamento de imagens."""
import logging
import os
import re
import shutil
import subprocess
from pathlib import Path

import cv2
import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parent.parent
log = logging.getLogger("visioncore.media")
DATA_DIR = Path(os.getenv("VISIONCORE_DATA", PROJECT_ROOT / "data"))
PLATES_DIR = DATA_DIR / "plates"
PLATES_DIR.mkdir(parents=True, exist_ok=True)


def binary(name: str) -> str:
    env_name = "FFMPEG_PATH" if name == "ffmpeg" else "FFPROBE_PATH"
    return os.getenv(env_name) or shutil.which(name) or name


class CaptureError(RuntimeError):
    """Falha ao obter imagem da câmera. A mensagem já vem sem credenciais."""


_CREDENTIALS = re.compile(r"(rtsps?://)[^@/\s]+@", re.IGNORECASE)


def mask_url(text: str) -> str:
    """Esconde usuário e senha de URLs RTSP antes de mostrar ou registrar mensagens."""
    return _CREDENTIALS.sub(r"\1***@", text or "")


def ffmpeg_error(stderr: bytes | str, fallback: str) -> str:
    text = stderr.decode("utf-8", "replace") if isinstance(stderr, bytes) else (stderr or "")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return mask_url(lines[-1])[:240] if lines else fallback


def decode_jpeg(data: bytes) -> np.ndarray | None:
    return cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)


def save_jpeg(relative: str, image: np.ndarray, quality: int = 90) -> str:
    target = DATA_DIR / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    ok, buf = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, quality])
    if not ok:
        raise RuntimeError("Falha ao codificar JPEG")
    target.write_bytes(buf.tobytes())
    return relative.replace("\\", "/")


def data_path(relative: str) -> Path:
    """Resolve um caminho guardado no banco, sem permitir sair de DATA_DIR."""
    target = (DATA_DIR / relative).resolve()
    if DATA_DIR.resolve() not in target.parents:
        raise ValueError("Caminho fora da pasta de dados")
    return target


def read_image(relative: str) -> np.ndarray | None:
    path = data_path(relative)
    if not path.exists():
        return None
    return cv2.imread(str(path), cv2.IMREAD_COLOR)
