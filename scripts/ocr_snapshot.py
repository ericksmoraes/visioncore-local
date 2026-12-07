import sys
from pathlib import Path

def main():
    if len(sys.argv) != 2:
        print("Uso: python scripts/ocr_snapshot.py caminho\para\imagem.jpg")
        raise SystemExit(2)
    image_path = Path(sys.argv[1])
    if not image_path.exists():
        print(f"Arquivo não encontrado: {image_path}")
        raise SystemExit(2)
    try:
        import easyocr
    except ImportError:
        print("EasyOCR não instalado. Rode: pip install opencv-python easyocr")
        raise SystemExit(1)

    reader = easyocr.Reader(["pt", "en"], gpu=False)
    results = reader.readtext(str(image_path))
    if not results:
        print("Nenhum texto identificado.")
    for box, text, confidence in results:
        print(f"{confidence:.3f}\t{text}")

if __name__ == "__main__":
    main()
