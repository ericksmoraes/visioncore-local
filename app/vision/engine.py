"""Modelos de visão: YOLO (veículos/pessoas/placas), OpenCV (recorte e tratamento) e EasyOCR.

Tudo é carregado sob demanda. Se o ultralytics não estiver instalado ou nenhum modelo
de placa for fornecido, a detecção de placas usa um método clássico em OpenCV e só
aceita recortes cujo texto passe na validação de placa brasileira.
"""
import os
import threading
from pathlib import Path

import cv2
import numpy as np

from .plates import Learned, analyze_plate

PROJECT_ROOT = Path(__file__).resolve().parents[2]
MODELS_DIR = PROJECT_ROOT / "models"

COCO_PERSON = 0
COCO_VEHICLES = {2: "carro", 3: "moto", 5: "ônibus", 7: "caminhão"}
OCR_ALLOWLIST = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-"  # hífen ajuda a reconhecer a placa antiga
PLATE_ASPECT = 400 / 130  # placas brasileiras de carro: 400 × 130 mm


def _resolve_model(env_name: str, default_name: str) -> str | None:
    value = os.getenv(env_name)
    if value:
        return value
    candidate = MODELS_DIR / default_name
    return str(candidate) if candidate.exists() else None


class VisionEngine:
    def __init__(self):
        self.lock = threading.RLock()  # EasyOCR/YOLO não são garantidamente thread-safe
        self._reader = None
        self._object_model = None
        self._plate_model = None
        self._object_error = None
        self._plate_error = None
        self.device = "cpu"
        try:
            import torch
            if torch.cuda.is_available():
                self.device = "cuda"
                self.gpu_name = torch.cuda.get_device_name(0)
            else:
                self.gpu_name = None
        except ImportError:
            self.gpu_name = None
        self.object_model_path = os.getenv("VISIONCORE_OBJECT_MODEL", "yolov8n.pt")
        self.plate_model_path = _resolve_model("VISIONCORE_PLATE_MODEL", "plate.pt")

    # ---------- carregamento ----------
    @property
    def yolo_device(self):
        return 0 if self.device == "cuda" else "cpu"

    def reader(self):
        if self._reader is None:
            try:
                import easyocr
            except ImportError as exc:
                raise RuntimeError("EasyOCR não instalado. Rode: pip install -r requirements.txt") from exc
            self._reader = easyocr.Reader(["pt", "en"], gpu=self.device == "cuda", verbose=False)
        return self._reader

    def object_model(self):
        if self._object_model is None and self._object_error is None:
            try:
                from ultralytics import YOLO
                self._object_model = YOLO(self.object_model_path)
            except Exception as exc:  # ImportError ou falha de download/carregamento
                self._object_error = f"Detector de veículos/pessoas indisponível: {str(exc)[:160]}"
        return self._object_model

    def plate_model(self):
        if self.plate_model_path and self._plate_model is None and self._plate_error is None:
            try:
                from ultralytics import YOLO
                self._plate_model = YOLO(self.plate_model_path)
            except Exception as exc:
                self._plate_error = f"Modelo de placas não carregou ({self.plate_model_path}): {str(exc)[:160]}"
        return self._plate_model

    def info(self) -> dict:
        return {
            "device": self.device,
            "gpu_name": self.gpu_name,
            "ocr_loaded": self._reader is not None,
            "object_model": self.object_model_path,
            "object_model_loaded": self._object_model is not None,
            "object_model_error": self._object_error,
            "plate_model": self.plate_model_path,
            "plate_model_loaded": self._plate_model is not None,
            "plate_model_error": self._plate_error,
            "plate_detector": "yolo" if self._plate_model is not None else ("yolo (carregando)" if self.plate_model_path and not self._plate_error else "opencv"),
        }

    # ---------- detecção ----------
    def detect_objects(self, image: np.ndarray, conf: float = 0.35) -> list[dict]:
        model = self.object_model()
        if model is None:
            return []
        classes = [COCO_PERSON, *COCO_VEHICLES.keys()]
        with self.lock:
            result = model.predict(image, conf=conf, classes=classes, device=self.yolo_device,
                                       half=self.device == "cuda", verbose=False)[0]
        objects = []
        for box in result.boxes:
            cls = int(box.cls[0])
            objects.append({
                "kind": "person" if cls == COCO_PERSON else "vehicle",
                "label": "pessoa" if cls == COCO_PERSON else COCO_VEHICLES[cls],
                "conf": float(box.conf[0]),
                "box": [float(v) for v in box.xyxy[0].tolist()],
            })
        return objects

    def detect_plates(self, image: np.ndarray, vehicle_boxes: list[list[float]] | None = None,
                      conf: float = 0.35, zoom: float = 1.0) -> list[dict]:
        """Retorna caixas de placa em coordenadas de `image`.

        zoom > 1 ajuda com placas pequenas (câmeras traseiras ou distantes): o YOLO examina a imagem
        em resolução maior (640 px × zoom, até 1920) e o detector clássico procura numa imagem ampliada.
        """
        zoom = max(1.0, min(float(zoom or 1.0), 4.0))
        model = self.plate_model()
        if model is not None:
            imgsz = int(min(1920, max(640, round(640 * zoom / 32) * 32)))
            with self.lock:
                result = model.predict(image, conf=conf, imgsz=imgsz, device=self.yolo_device,
                                       half=self.device == "cuda", verbose=False)[0]
            return [{"box": [float(v) for v in b.xyxy[0].tolist()], "conf": float(b.conf[0]), "detector": "yolo"}
                    for b in result.boxes]
        # Sem modelo de placas: busca clássica, restrita aos veículos quando eles foram detectados.
        work = image
        if zoom > 1.0:
            work = cv2.resize(image, None, fx=zoom, fy=zoom, interpolation=cv2.INTER_CUBIC)
        areas = [[v * zoom for v in box] for box in vehicle_boxes] if vehicle_boxes else [[0, 0, work.shape[1], work.shape[0]]]
        found = []
        for vx1, vy1, vx2, vy2 in areas:
            x1, y1, x2, y2 = int(max(0, vx1)), int(max(0, vy1)), int(min(work.shape[1], vx2)), int(min(work.shape[0], vy2))
            if x2 - x1 < 40 or y2 - y1 < 20:
                continue
            for box, score in find_plate_candidates(work[y1:y2, x1:x2]):
                found.append({"box": [(box[0] + x1) / zoom, (box[1] + y1) / zoom, (box[2] + x1) / zoom, (box[3] + y1) / zoom],
                              "conf": score, "detector": "opencv"})
        return found

    # ---------- reconhecimento ----------
    def recognize(self, crop: np.ndarray, learned: Learned | None = None, strict: bool = True) -> dict:
        """Corrige perspectiva/iluminação, lê os caracteres e valida o formato.

        strict=True (padrão): só aceita texto de exatamente 7 caracteres no padrão LLL-NNNN ou LLLNLNN,
        com no máximo 1 caractere corrigido. A cor da placa (faixa azul do Mercosul) decide o formato
        quando a imagem tem cor. Leituras rejeitadas trazem o motivo em "reject".
        """
        rectified, rectified_ok = rectify_plate(crop)
        # A correção de perspectiva às vezes isola só a área branca do texto, sem a faixa azul;
        # por isso a faixa é procurada também no recorte original.
        bands = {detect_band(crop, False)}
        if rectified_ok:
            bands.add(detect_band(rectified, True))
        band = "mercosul" if "mercosul" in bands else ("antiga" if "antiga" in bands else None)
        enhanced = enhance_plate(rectified)
        variants = [("tratada", enhanced), ("original", upscale(rectified))]
        best = None
        reader = self.reader()
        for name, img in variants:
            with self.lock:
                results = reader.readtext(img, allowlist=OCR_ALLOWLIST, detail=1, paragraph=False)
            text, conf = join_plate_tokens(results)
            info = analyze_plate(text, learned, strict=strict, band=band)
            candidate = {"raw_text": text, "plate": info["plate"], "format": info["format"], "window": info["window"],
                         "confidence": conf, "variant": name, "band": band, "corrections": info["corrections"],
                         "reject": info["reject"]}
            if best is None or _rank(candidate) > _rank(best):
                best = candidate
            if not candidate["reject"] and candidate["format"] != "invalida" and conf >= 0.8:
                break  # leitura boa o bastante; poupa a segunda passada
        best["processed"] = enhanced
        return best

    def read_text(self, image: np.ndarray, min_conf: float = 0.45) -> list[tuple[str, float]]:
        with self.lock:
            results = self.reader().readtext(image)
        out = []
        for _box, text, conf in results:
            text = " ".join(str(text).split()).strip()
            if text and float(conf) >= min_conf:
                out.append((text, float(conf)))
        return out


def _rank(c: dict) -> tuple:
    return (c["format"] != "invalida" and not c.get("reject"), -c.get("corrections", 0), c["confidence"])


def join_plate_tokens(results) -> tuple[str, float]:
    """Une os trechos lidos na ordem de leitura (linha a linha), descartando textos pequenos
    como "BRASIL" ou o nome da cidade. Placas de moto têm duas linhas (ABC / 1D23)."""
    tokens = []
    for box, text, conf in results:
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        tokens.append({"x": min(xs), "cy": (min(ys) + max(ys)) / 2, "h": max(ys) - min(ys),
                       "text": str(text), "conf": float(conf)})
    if not tokens:
        return "", 0.0
    tallest = max(t["h"] for t in tokens)
    main = [t for t in tokens if t["h"] >= 0.5 * tallest]
    lines: list[list[dict]] = []
    for t in sorted(main, key=lambda t: t["cy"]):
        if lines and abs(t["cy"] - lines[-1][0]["cy"]) < 0.5 * tallest:
            lines[-1].append(t)
        else:
            lines.append([t])
    ordered = [t for line in lines for t in sorted(line, key=lambda t: t["x"])]
    text = "".join(t["text"] for t in ordered)
    conf = sum(t["conf"] for t in ordered) / len(ordered)
    return text, conf


def detect_band(img: np.ndarray, plate_only: bool) -> str | None:
    """Faixa azul no topo = placa Mercosul. Retorna None quando não dá para afirmar
    (imagem sem cor, como no infravermelho noturno, ou lataria azul encostada na placa).

    plate_only: a imagem é só a placa (perspectiva corrigida). Caso contrário é o recorte com
    margem, que pode conter lataria: aí a faixa precisa ser delimitada (algo não azul acima e o
    fundo claro da placa logo abaixo), medida só nas colunas centrais.
    """
    if img is None or img.ndim != 3 or img.size == 0:
        return None
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    h, w = hsv.shape[:2]
    if float(hsv[..., 1].mean()) < 22:  # imagem praticamente sem cor
        return None
    core = hsv[:, int(w * 0.15):max(int(w * 0.15) + 2, int(w * 0.85))]
    blue = (core[..., 0] >= 95) & (core[..., 0] <= 130) & (core[..., 1] >= 80) & (core[..., 2] >= 40)
    row_blue = blue.mean(axis=1) > (0.45 if plate_only else 0.6)
    limit = max(3, int(h * 0.45))
    min_rows = max(2, int(h * 0.05))
    if plate_only:
        return "mercosul" if row_blue[:max(2, int(h * 0.32))].sum() >= min_rows else None
    idx = np.flatnonzero(row_blue[:limit])
    if idx.size == 0:
        return None
    start = int(idx[0])
    end = start
    while end + 1 < h and row_blue[end + 1]:
        end += 1
    if end - start + 1 < min_rows or start < 2:
        return None  # faixa encostada no topo do recorte: pode ser lataria azul
    below = core[end + 1:min(h, end + 1 + max(2, int(h * 0.15)))]
    if below.size == 0:
        return None
    bright = (below[..., 2] > 130) & (below[..., 1] < 70)
    return "mercosul" if bright.mean() > 0.5 else None


# ---------- OpenCV: detecção clássica e tratamento ----------
def find_plate_candidates(image: np.ndarray, max_candidates: int = 6) -> list[tuple[list[float], float]]:
    """Regiões retangulares com bordas verticais densas e proporção de placa."""
    h, w = image.shape[:2]
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if image.ndim == 3 else image
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (13, 5))
    blackhat = cv2.morphologyEx(gray, cv2.MORPH_BLACKHAT, kernel)
    grad = cv2.Sobel(blackhat, cv2.CV_32F, 1, 0, ksize=-1)
    grad = np.absolute(grad)
    grad = cv2.normalize(grad, None, 0, 255, cv2.NORM_MINMAX).astype("uint8")
    grad = cv2.GaussianBlur(grad, (5, 5), 0)
    grad = cv2.morphologyEx(grad, cv2.MORPH_CLOSE, kernel)
    _, thresh = cv2.threshold(grad, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
    thresh = cv2.erode(thresh, None, iterations=2)
    thresh = cv2.dilate(thresh, None, iterations=2)
    contours, _ = cv2.findContours(thresh, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    candidates = []
    for c in contours:
        x, y, cw, ch = cv2.boundingRect(c)
        if ch < 12 or cw < 40:
            continue
        aspect = cw / float(ch)
        if not 2.0 <= aspect <= 7.5 or cw > 0.6 * w:
            continue
        fill = cv2.contourArea(c) / float(cw * ch)
        score = max(0.05, min(1.0, 0.5 * fill + 0.5 * (1 - abs(aspect - 4.5) / 5)))
        # A região encontrada cobre só os caracteres; a margem aproxima a placa inteira.
        pad_x, pad_y = int(cw * 0.10), int(ch * 0.45)
        box = [max(0, x - pad_x), max(0, y - pad_y), min(w, x + cw + pad_x), min(h, y + ch + pad_y)]
        candidates.append((box, round(score, 3)))
    candidates.sort(key=lambda item: item[1], reverse=True)
    return candidates[:max_candidates]


def crop_box(frame: np.ndarray, box, pad: float = 0.06) -> np.ndarray:
    h, w = frame.shape[:2]
    x1, y1, x2, y2 = box
    px, py = (x2 - x1) * pad, (y2 - y1) * pad * 2
    x1, y1 = int(max(0, x1 - px)), int(max(0, y1 - py))
    x2, y2 = int(min(w, x2 + px)), int(min(h, y2 + py))
    return frame[y1:max(y2, y1 + 1), x1:max(x2, x1 + 1)]


def _order_points(pts: np.ndarray) -> np.ndarray:
    rect = np.zeros((4, 2), dtype="float32")
    s = pts.sum(axis=1)
    d = np.diff(pts, axis=1).ravel()
    rect[0], rect[2] = pts[np.argmin(s)], pts[np.argmax(s)]
    rect[1], rect[3] = pts[np.argmin(d)], pts[np.argmax(d)]
    return rect


def rectify_plate(crop: np.ndarray) -> tuple[np.ndarray, bool]:
    """Corrige perspectiva quando encontra o contorno de 4 cantos da placa."""
    if crop.size == 0:
        return crop, False
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY) if crop.ndim == 3 else crop
    h, w = gray.shape
    blur = cv2.bilateralFilter(gray, 7, 50, 50)
    edges = cv2.dilate(cv2.Canny(blur, 50, 150), None, iterations=1)
    contours, _ = cv2.findContours(edges, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    for c in sorted(contours, key=cv2.contourArea, reverse=True)[:5]:
        if cv2.contourArea(c) < 0.35 * w * h:
            break
        approx = cv2.approxPolyDP(c, 0.04 * cv2.arcLength(c, True), True)
        if len(approx) != 4:
            continue
        src = _order_points(approx.reshape(4, 2).astype("float32"))
        out_w = int(max(np.linalg.norm(src[0] - src[1]), np.linalg.norm(src[3] - src[2]), 240))
        out_h = int(out_w / PLATE_ASPECT)
        dst = np.array([[0, 0], [out_w - 1, 0], [out_w - 1, out_h - 1], [0, out_h - 1]], dtype="float32")
        matrix = cv2.getPerspectiveTransform(src, dst)
        return cv2.warpPerspective(crop, matrix, (out_w, out_h)), True
    return crop, False


def upscale(img: np.ndarray, target_h: int = 110) -> np.ndarray:
    h = img.shape[0]
    if h >= target_h or h == 0:
        return img
    scale = target_h / h
    return cv2.resize(img, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)


def enhance_plate(img: np.ndarray) -> np.ndarray:
    """Equaliza iluminação (CLAHE), corrige imagens escuras e reduz ruído."""
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
    gray = upscale(gray)
    mean = float(gray.mean()) if gray.size else 128.0
    if mean < 90:  # imagem escura (noite/contraluz): gama < 1 clareia
        gamma = 0.6
        table = np.array([((i / 255.0) ** gamma) * 255 for i in range(256)], dtype="uint8")
        gray = cv2.LUT(gray, table)
    gray = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(8, 8)).apply(gray)
    return cv2.fastNlMeansDenoising(gray, None, h=7, templateWindowSize=7, searchWindowSize=21)


ENGINE = VisionEngine()
