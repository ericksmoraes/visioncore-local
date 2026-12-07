"""Testa o pipeline de placas em uma imagem, sem câmera.

Uso:
  python scripts/ler_placa.py foto.jpg
Gera foto_resultado.jpg com as caixas e o texto lido.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cv2  # noqa: E402

from app.vision.engine import ENGINE, crop_box  # noqa: E402


def main():
    if len(sys.argv) != 2:
        raise SystemExit("Uso: python scripts/ler_placa.py caminho\\para\\imagem.jpg")
    path = Path(sys.argv[1])
    frame = cv2.imread(str(path))
    if frame is None:
        raise SystemExit(f"Não foi possível abrir {path}")
    vehicles = [o["box"] for o in ENGINE.detect_objects(frame) if o["kind"] == "vehicle"] or None
    info = ENGINE.info()
    print(f"Dispositivo: {info['device']} | detector de placas: {info['plate_detector']} | veículos encontrados: {len(vehicles or [])}")
    detections = ENGINE.detect_plates(frame, vehicles)
    if not detections:
        print("Nenhuma região com aparência de placa foi encontrada.")
    out = frame.copy()
    for det in detections:
        reading = ENGINE.recognize(crop_box(frame, det["box"]))
        x1, y1, x2, y2 = map(int, det["box"])
        ok = reading["format"] != "invalida"
        color = (120, 230, 110) if ok else (90, 90, 230)
        cv2.rectangle(out, (x1, y1), (x2, y2), color, 2)
        cv2.putText(out, reading["plate"] or "?", (x1, max(18, y1 - 6)), cv2.FONT_HERSHEY_SIMPLEX, 0.7, color, 2)
        print(f"{reading['plate']:<8} formato={reading['format']:<9} ocr={reading['confidence']:.2f} "
              f"det={det['conf']:.2f} ({det['detector']}) bruto='{reading['raw_text']}'")
    target = path.with_name(path.stem + "_resultado.jpg")
    cv2.imwrite(str(target), out)
    print(f"Imagem anotada: {target}")


if __name__ == "__main__":
    main()
