"""Assinatura visual de um recorte de placa, para saber se é a MESMA placa ou outra no mesmo lugar.

Compara as bordas verticais dos caracteres (o que difere de uma placa para outra), não o brilho
(faixa azul e fundo branco são iguais em todas). Tolera pequenos deslocamentos buscando o melhor
alinhamento. Resultado ~1 para a mesma placa, bem menor para placas diferentes.
"""
import cv2
import numpy as np

SIZE = (96, 32)
# Atenção: placas brasileiras têm a mesma fonte e layout, então duas placas que diferem por um
# caractere ficam visualmente quase iguais. A assinatura serve só para detectar que a imagem MUDOU
# (e então reler); quem decide se é o mesmo veículo é o OCR.
CHANGED_BELOW = 0.90


def signature(crop: np.ndarray) -> np.ndarray | None:
    if crop is None or crop.size == 0:
        return None
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY) if crop.ndim == 3 else crop
    gray = cv2.resize(gray, SIZE, interpolation=cv2.INTER_AREA)
    gray = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(4, 2)).apply(gray)  # reduz efeito de luz
    edges = np.abs(cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3))
    edges = cv2.GaussianBlur(edges, (3, 3), 0)
    if float(edges.std()) < 1e-3:
        return None
    return edges


def similarity(a: np.ndarray | None, b: np.ndarray | None) -> float:
    """Melhor correlação entre as duas assinaturas, permitindo deslocamento de até ~10%."""
    if a is None or b is None or a.shape != b.shape:
        return 0.0
    h, w = a.shape
    mx, my = max(1, int(w * 0.1)), max(1, int(h * 0.12))
    best = -1.0
    for x, y in ((a, b), (b, a)):
        template = y[my:h - my, mx:w - mx]
        score = cv2.matchTemplate(x, template, cv2.TM_CCOEFF_NORMED)
        best = max(best, float(score.max()))
    return best
