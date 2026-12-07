"""Área de detecção desenhada pelo usuário (polígono normalizado 0–1)."""
import json

import cv2
import numpy as np


def parse_roi(raw) -> list[tuple[float, float]] | None:
    if not raw:
        return None
    try:
        points = json.loads(raw) if isinstance(raw, str) else raw
        poly = [(min(max(float(x), 0.0), 1.0), min(max(float(y), 0.0), 1.0)) for x, y in points]
    except (ValueError, TypeError):
        return None
    return poly if len(poly) >= 3 else None


class Region:
    """Recorte retangular do quadro que envolve o polígono, com o exterior mascarado."""

    def __init__(self, frame: np.ndarray, poly_norm: list[tuple[float, float]] | None):
        h, w = frame.shape[:2]
        if poly_norm is None:
            self.x0 = self.y0 = 0
            self.image = frame
            self.masked = frame
            self.poly = None
            return
        pts = np.array([[x * w, y * h] for x, y in poly_norm], dtype=np.float32)
        x0, y0 = np.floor(pts.min(axis=0)).astype(int)
        x1, y1 = np.ceil(pts.max(axis=0)).astype(int)
        x0, y0 = max(0, x0), max(0, y0)
        x1, y1 = min(w, max(x1, x0 + 2)), min(h, max(y1, y0 + 2))
        self.x0, self.y0 = int(x0), int(y0)
        self.image = frame[y0:y1, x0:x1]
        self.poly = (pts - [x0, y0]).astype(np.int32)
        mask = np.zeros(self.image.shape[:2], dtype=np.uint8)
        cv2.fillPoly(mask, [self.poly], 255)
        self.masked = cv2.bitwise_and(self.image, self.image, mask=mask)

    def contains(self, box) -> bool:
        """Verdadeiro se o centro da caixa (coords da região) está dentro do polígono."""
        if self.poly is None:
            return True
        cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
        return cv2.pointPolygonTest(self.poly, (float(cx), float(cy)), False) >= 0

    def to_frame(self, box) -> list[float]:
        return [box[0] + self.x0, box[1] + self.y0, box[2] + self.x0, box[3] + self.y0]


def iou(a, b) -> float:
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0
