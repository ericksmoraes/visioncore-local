"""Detecção e escolha de GPU: decodificação de vídeo (FFmpeg) e processamento (PyTorch)."""
import os
import platform
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from .media import binary

# Ordem de preferência no modo automático. Quick Sync (qsv) fica de fora: exige formato de
# saída próprio; no Windows, d3d11va já usa a GPU Intel.
CANDIDATES = {
    "Windows": ["cuda", "d3d11va", "dxva2"],
    "Linux": ["cuda", "vaapi"],
    "Darwin": ["videotoolbox"],
}
LABELS = {
    "cuda": "NVIDIA NVDEC (cuda)",
    "d3d11va": "DirectX 11 (d3d11va), qualquer GPU no Windows",
    "dxva2": "DirectX 9 (dxva2), GPUs antigas",
    "vaapi": "VA-API (Intel/AMD no Linux)",
    "videotoolbox": "VideoToolbox (macOS)",
    "none": "Desligado (CPU)",
}
FAIL_MARKERS = ("Device creation failed", "No device available", "Hardware device setup failed",
                "Failed setup for format", "hwaccel initialisation returned error", "Cannot load")

_lock = threading.Lock()
_cache: dict = {}


def _sample() -> Path | None:
    """Vídeo H.264 curto gerado localmente para testar a decodificação."""
    path = Path(tempfile.gettempdir()) / "visioncore_hwtest.mp4"
    if path.exists() and path.stat().st_size > 0:
        return path
    cmd = [binary("ffmpeg"), "-hide_banner", "-loglevel", "error", "-f", "lavfi",
           "-i", "testsrc=size=1280x720:rate=15", "-t", "1", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-y", str(path)]
    try:
        ok = subprocess.run(cmd, capture_output=True, timeout=30).returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired):
        ok = False
    return path if ok else None


def _listed() -> list[str]:
    try:
        out = subprocess.run([binary("ffmpeg"), "-hide_banner", "-hwaccels"], capture_output=True, text=True, timeout=10).stdout
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return []
    return [line.strip() for line in out.splitlines()[1:] if line.strip()]


def _test(hw: str, sample: Path) -> tuple[bool, str]:
    cmd = [binary("ffmpeg"), "-hide_banner", "-loglevel", "warning", "-hwaccel", hw, "-i", str(sample), "-f", "null", "-"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        return False, "tempo esgotado"
    failed = r.returncode != 0 or any(m in r.stderr for m in FAIL_MARKERS)
    detail = next((line.strip() for line in r.stderr.splitlines() if any(m in line for m in FAIL_MARKERS)), "")
    return (not failed), (detail or ("falhou" if failed else "ok"))[:200]


def probe(force: bool = False) -> dict:
    """Testa cada método de decodificação por GPU que o FFmpeg oferece neste sistema (resultado em cache)."""
    with _lock:
        if _cache and not force:
            return _cache
        listed = _listed()
        candidates = [hw for hw in CANDIDATES.get(platform.system(), []) if hw in listed]
        sample = _sample()
        results = {}
        for hw in candidates:
            results[hw] = _test(hw, sample) if sample else (False, "não foi possível gerar vídeo de teste (libx264)")
        working = [hw for hw in candidates if results[hw][0]]
        _cache.clear()
        _cache.update({
            "listed": listed,
            "tested": {hw: {"ok": ok, "detail": d, "label": LABELS.get(hw, hw)} for hw, (ok, d) in results.items()},
            "working": working,
            "best": working[0] if working else None,
            "probed_at": time.time(),
        })
        return _cache


def resolve(mode: str) -> str | None:
    """Converte a configuração (auto/none/método) no método a usar, ou None para CPU."""
    if mode == "none":
        return None
    info = probe()
    if mode == "auto":
        return info["best"]
    return mode if mode in info["working"] else None


def nvidia_smi() -> list[dict] | None:
    exe = shutil.which("nvidia-smi")
    if not exe:
        return None
    fields = "name,utilization.gpu,utilization.decoder,memory.used,memory.total,temperature.gpu,driver_version"
    try:
        out = subprocess.run([exe, f"--query-gpu={fields}", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=5).stdout
    except (subprocess.TimeoutExpired, OSError):
        return None
    gpus = []
    for line in out.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 7:
            continue
        num = lambda v: float(v) if v.replace(".", "", 1).isdigit() else None
        gpus.append({"name": parts[0], "util": num(parts[1]), "decoder_util": num(parts[2]),
                     "mem_used": num(parts[3]), "mem_total": num(parts[4]), "temp": num(parts[5]),
                     "driver": parts[6]})
    return gpus


def torch_info() -> dict:
    try:
        import torch
    except ImportError:
        return {"installed": False}
    cuda = torch.cuda.is_available()
    return {"installed": True, "version": torch.__version__, "cuda_available": cuda,
            "cuda_build": torch.version.cuda, "device_name": torch.cuda.get_device_name(0) if cuda else None}


def system_load() -> dict:
    try:
        import psutil
    except ImportError:
        return {}
    mem = psutil.virtual_memory()
    return {"cpu_percent": psutil.cpu_percent(interval=None), "cpu_count": os.cpu_count(),
            "mem_percent": mem.percent, "mem_used_gb": round(mem.used / 1e9, 1), "mem_total_gb": round(mem.total / 1e9, 1)}
