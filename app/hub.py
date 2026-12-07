"""Uma conexão RTSP por câmera, compartilhada por tudo (vídeo ao vivo, snapshot, análise).

Um único FFmpeg por câmera decodifica continuamente (na GPU, quando disponível) e gera duas saídas:
  - prévia: largura reduzida e FPS de vídeo, para a grade ao vivo (stdout);
  - completa: até 1920 px e poucos quadros/s, para leitura de placas e snapshots (soquete local).
A conexão fica aberta por LINGER segundos após o último uso e reconecta sozinha se a câmera cair.
"""
import logging
import os
import socket
import subprocess
import threading
import time
from collections import deque

from . import gpu
from .media import CaptureError, binary, ffmpeg_error

log = logging.getLogger("visioncore.hub")

LINGER = float(os.getenv("VISIONCORE_STREAM_LINGER", "90"))
PREVIEW_FPS = int(os.getenv("VISIONCORE_STREAM_FPS", "8"))
PREVIEW_WIDTH = int(os.getenv("VISIONCORE_PREVIEW_WIDTH", "960"))
FULL_FPS = int(os.getenv("VISIONCORE_FULL_FPS", "3"))
FULL_WIDTH = 1920
NATIVE = 0  # largura 0 = resolução nativa da câmera


def full_width_for(camera) -> int:
    return NATIVE if getattr(camera, "native_resolution", False) else FULL_WIDTH
IDLE_TIMEOUT = 15.0

# Modo de decodificação: "auto", "none" ou um método (cuda, d3d11va...). Definido pela tela Sistema.
DECODE = {"mode": os.getenv("VISIONCORE_HWACCEL", "auto")}

# Último quadro de prévia de cada câmera, mantido após a conexão fechar (mostrado enquanto reconecta).
LAST_FRAMES: dict[int, tuple[bytes, float]] = {}

SOI, EOI = b"\xff\xd8", b"\xff\xd9"


class JpegSplitter:
    """Separa JPEGs concatenados (saída image2pipe/mjpeg do FFmpeg)."""

    def __init__(self):
        self.buf = bytearray()

    def feed(self, data: bytes) -> list[bytes]:
        self.buf += data
        frames = []
        while True:
            start = self.buf.find(SOI)
            if start < 0:
                keep = self.buf.endswith(b"\xff")
                self.buf.clear()
                if keep:
                    self.buf += b"\xff"
                return frames
            end = self.buf.find(EOI, start + 2)
            if end < 0:
                if start:
                    del self.buf[:start]
                return frames
            frames.append(bytes(self.buf[start:end + 2]))
            del self.buf[:end + 2]


class Slot:
    """Último quadro de uma saída, com número de sequência."""

    def __init__(self):
        self.frame: bytes | None = None
        self.time = 0.0
        self.seq = 0


class CameraHub:
    def __init__(self, camera_id: int, url: str, full_width: int = FULL_WIDTH):
        self.camera_id = camera_id
        self.url = url
        self.full_width = full_width
        self.cond = threading.Condition()
        self.preview = Slot()
        self.full = Slot()
        self.error: str | None = None
        self.error_time = 0.0
        self.viewers = 0
        self.last_used = time.monotonic()
        self.stopped = False
        self.decoder = "conectando"
        self.decoder_note: str | None = None
        self.force_cpu = False
        self._stop = threading.Event()
        self._proc: subprocess.Popen | None = None
        self._last_bytes = time.monotonic()
        self._idle_killed = False
        self._linger_killed = False
        self._full_stalled = False
        self._frame_times: deque[float] = deque(maxlen=40)
        threading.Thread(target=self._run, name=f"camera-hub-{camera_id}", daemon=True).start()

    # ---------- uso ----------
    @property
    def seq(self) -> int:
        return self.preview.seq

    def touch(self):
        self.last_used = time.monotonic()

    def add_viewer(self):
        with self.cond:
            self.viewers += 1
        self.touch()

    def remove_viewer(self):
        with self.cond:
            self.viewers = max(0, self.viewers - 1)
        self.touch()

    def _unused(self) -> bool:
        return self.viewers == 0 and time.monotonic() - self.last_used > LINGER

    def state(self) -> tuple[str, str | None]:
        if self.preview.frame is not None and time.monotonic() - self.preview.time < 3:
            return "live", None
        if self.error:
            return "error", self.error
        return "connecting", None

    def fps(self) -> float:
        times = [t for t in self._frame_times if time.monotonic() - t < 5]
        if len(times) < 2:
            return 0.0
        return round((len(times) - 1) / (times[-1] - times[0]), 1) if times[-1] > times[0] else 0.0

    def latest(self, max_age: float = 2.0, timeout: float = 20.0, kind: str = "full") -> bytes:
        """Quadro JPEG recente (kind="full" para placas/snapshot, "preview" para vídeo)."""
        self.touch()
        slot = self.full if kind == "full" else self.preview
        # A saída completa tem poucos quadros/s; tolera um pouco mais de idade.
        if kind == "full":
            max_age = max(max_age, 1.5 / FULL_FPS)
        asked = time.monotonic()
        deadline = asked + timeout
        with self.cond:
            while True:
                now = time.monotonic()
                if slot.frame is not None and now - slot.time <= max_age:
                    return slot.frame
                if self.stopped:
                    raise CaptureError(self.error or "Conexão com a câmera encerrada.")
                if self.error and self.error_time >= asked:
                    raise CaptureError(self.error)
                if now >= deadline:
                    raise CaptureError(self.error or f"Sem imagem da câmera em {int(timeout)} s.")
                self.cond.wait(min(1.0, deadline - now))

    def wait_next(self, after_seq: int, timeout: float = 1.0) -> tuple[int, bytes | None]:
        self.touch()
        with self.cond:
            if self.preview.seq == after_seq and not self.stopped:
                self.cond.wait(timeout)
            if self.preview.seq != after_seq and self.preview.frame is not None:
                return self.preview.seq, self.preview.frame
            return after_seq, None

    def stop(self):
        self.stopped = True
        self._stop.set()
        proc = self._proc
        if proc and proc.poll() is None:
            proc.kill()
        with self.cond:
            self.cond.notify_all()

    # ---------- conexão ----------
    def _command(self, hw: str | None, port: int) -> list[str]:
        cmd = [binary("ffmpeg"), "-hide_banner", "-loglevel", "error", "-rtsp_transport", "tcp",
               "-analyzeduration", "1000000", "-probesize", "1000000", "-fflags", "nobuffer", "-flags", "low_delay"]
        if hw:
            cmd += ["-hwaccel", hw]  # decodificação na GPU; quadros voltam à memória para os filtros
        full_filter = (f"fps={FULL_FPS},scale='min({self.full_width},iw)':-2" if self.full_width
                       else f"fps={FULL_FPS}")  # 0 = resolução nativa
        graph = (f"[0:v]split=2[a][b];"
                 f"[a]fps={PREVIEW_FPS},scale='min({PREVIEW_WIDTH},iw)':-2[p];"
                 f"[b]{full_filter}[f]")
        cmd += ["-i", self.url, "-an",
                "-filter_complex", graph,
                "-map", "[p]", "-q:v", "5", "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1",
                "-map", "[f]", "-q:v", "3", "-f", "image2pipe", "-vcodec", "mjpeg",
                f"tcp://127.0.0.1:{port}?tcp_nodelay=1"]
        return cmd

    def _publish(self, slot: Slot, frame: bytes):
        now = time.monotonic()
        with self.cond:
            slot.frame, slot.time = frame, now
            slot.seq += 1
            self.error = None
            self.cond.notify_all()
        if slot is self.preview:
            self._frame_times.append(now)
            LAST_FRAMES[self.camera_id] = (frame, time.time())

    def _fail(self, message: str):
        with self.cond:
            self.error, self.error_time = message, time.monotonic()
            self.cond.notify_all()

    def _watchdog(self, proc: subprocess.Popen):
        started = time.monotonic()
        while proc.poll() is None:
            now = time.monotonic()
            # A prévia pode continuar chegando enquanto a saída completa (usada pelas placas) parou:
            # nesse caso reinicia, senão a análise ficaria sem imagem.
            preview_ok = self.preview.frame is not None and now - self.preview.time < 3
            full_age = now - self.full.time if self.full.frame is not None else now - started
            if preview_ok and now - started > 20 and full_age > IDLE_TIMEOUT:
                self._full_stalled = True
                proc.kill()
                break
            if self._stop.is_set():
                proc.kill()
                break
            if self._unused():
                self._linger_killed = True
                proc.kill()
                break
            if time.monotonic() - self._last_bytes > IDLE_TIMEOUT:
                self._idle_killed = True
                proc.kill()
                break
            time.sleep(0.5)

    def _read_full(self, server: socket.socket, proc: subprocess.Popen):
        conn = None
        try:
            while conn is None and proc.poll() is None:
                try:
                    conn, _ = server.accept()
                except socket.timeout:
                    continue
        except OSError:
            return
        finally:
            server.close()
        if conn is None:
            return
        splitter = JpegSplitter()
        with conn:
            while True:
                try:
                    data = conn.recv(262144)
                except OSError:
                    return
                if not data:
                    return
                for frame in splitter.feed(data):
                    self._publish(self.full, frame)

    def _read_preview(self, proc: subprocess.Popen) -> int:
        splitter = JpegSplitter()
        count = 0
        while True:
            chunk = proc.stdout.read1(262144)
            if not chunk:
                return count
            self._last_bytes = time.monotonic()
            for frame in splitter.feed(chunk):
                self._publish(self.preview, frame)
                count += 1

    def _run(self):
        backoff = 1.0
        while not self._stop.is_set():
            hw = None if self.force_cpu else gpu.resolve(DECODE["mode"])
            self.decoder = hw or "cpu"
            self._idle_killed = self._linger_killed = self._full_stalled = False
            self._last_bytes = time.monotonic()
            server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            server.settimeout(0.5)
            try:
                proc = subprocess.Popen(self._command(hw, server.getsockname()[1]),
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            except FileNotFoundError:
                server.close()
                self._fail("FFmpeg não encontrado. Instale FFmpeg e adicione-o ao PATH.")
                break
            self._proc = proc
            tail: deque[bytes] = deque(maxlen=20)
            threading.Thread(target=lambda: tail.extend(proc.stderr), daemon=True).start()
            threading.Thread(target=self._watchdog, args=(proc,), daemon=True).start()
            full_reader = threading.Thread(target=self._read_full, args=(server, proc), daemon=True)
            full_reader.start()
            frames = self._read_preview(proc)
            proc.wait()
            full_reader.join(timeout=2)
            if self._stop.is_set() or self._unused():
                break
            if self._linger_killed:
                continue
            if self._full_stalled:
                log.warning("Câmera %s: imagem completa parou de chegar; reconectando", self.camera_id)
                continue
            message = (f"Sem imagem da câmera em {int(IDLE_TIMEOUT)} s." if self._idle_killed
                       else ffmpeg_error(b"".join(tail), "A conexão com a câmera foi encerrada."))
            if hw and frames == 0:
                # A GPU não decodificou este stream (codec/perfil não suportado, driver): usa CPU.
                self.force_cpu = True
                self.decoder_note = f"GPU ({hw}) não decodificou esta câmera; usando CPU. Motivo: {message}"
                log.warning("Câmera %s: %s", self.camera_id, self.decoder_note)
                continue
            self._fail(message)
            log.warning("Câmera %s: %s (reconectando)", self.camera_id, message)
            backoff = 1.0 if frames else min(backoff * 2, 15.0)
            self._stop.wait(backoff)
        self.stopped = True
        with self.cond:
            self.cond.notify_all()


class HubManager:
    def __init__(self):
        self._lock = threading.Lock()
        self._hubs: dict[int, CameraHub] = {}

    def get(self, camera_id: int, url: str, full_width: int = FULL_WIDTH) -> CameraHub:
        with self._lock:
            hub = self._hubs.get(camera_id)
            if hub is not None and (hub.url != url or hub.full_width != full_width):
                hub.stop()  # URL ou resolução alterada: reconecta
                hub = None
            if hub is None or hub.stopped:
                hub = CameraHub(camera_id, url, full_width)
                self._hubs[camera_id] = hub
            hub.touch()
            return hub

    def for_camera(self, camera) -> CameraHub:
        return self.get(camera.id, camera.rtsp_url, full_width_for(camera))

    def peek(self, camera_id: int) -> CameraHub | None:
        with self._lock:
            return self._hubs.get(camera_id)

    def stop(self, camera_id: int):
        with self._lock:
            hub = self._hubs.pop(camera_id, None)
        if hub:
            hub.stop()
        LAST_FRAMES.pop(camera_id, None)

    def restart_all(self):
        """Reconecta todas as câmeras (ex.: mudança do modo de GPU). Consumidores reabrem sozinhos."""
        with self._lock:
            hubs = list(self._hubs.values())
            self._hubs.clear()
        for hub in hubs:
            hub.stop()

    stop_all = restart_all

    def status(self) -> dict:
        with self._lock:
            hubs = dict(self._hubs)
        out = {}
        for cid, h in hubs.items():
            state, message = h.state()
            out[cid] = {"state": state, "error": message, "viewers": h.viewers, "decoder": h.decoder,
                        "decoder_note": h.decoder_note, "fps": h.fps(), "stopped": h.stopped}
        return out


HUBS = HubManager()
