"""Treina (ajusta) um detector de placas YOLO com o dataset exportado pela tela Treinamento.

Uso:
  python scripts/train_plate_detector.py caminho\\para\\detector\\data.yaml [--epochs 80] [--base yolov8n.pt]

Ao final, o melhor modelo é copiado para models/plate.pt e passa a ser usado pela análise
na próxima vez que ela for iniciada (reinicie o servidor).
"""
import argparse
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("data", help="data.yaml da pasta detector/ do dataset exportado")
    parser.add_argument("--epochs", type=int, default=80)
    parser.add_argument("--base", default="yolov8n.pt", help="modelo base (ou um models/plate.pt anterior)")
    parser.add_argument("--imgsz", type=int, default=960)
    args = parser.parse_args()

    data = Path(args.data).resolve()
    if not data.exists():
        raise SystemExit(f"Arquivo não encontrado: {data}")
    try:
        import torch
        from ultralytics import YOLO
    except ImportError:
        raise SystemExit("Instale as dependências: pip install -r requirements.txt")

    device = 0 if torch.cuda.is_available() else "cpu"
    print(f"Treinando em {'GPU' if device == 0 else 'CPU'} com {data}")
    model = YOLO(args.base)
    results = model.train(data=str(data), epochs=args.epochs, imgsz=args.imgsz, device=device,
                          project=str(ROOT / "runs"), name="plate", exist_ok=True,
                          batch=8 if device == "cpu" else 16, patience=20)
    best = Path(results.save_dir) / "weights" / "best.pt"
    if not best.exists():
        raise SystemExit("Treino terminou sem gerar best.pt; veja a pasta runs/plate.")
    target = ROOT / "models" / "plate.pt"
    target.parent.mkdir(exist_ok=True)
    if target.exists():
        backup = target.with_name("plate_anterior.pt")
        shutil.copy2(target, backup)
        print(f"Modelo anterior salvo em {backup}")
    shutil.copy2(best, target)
    print(f"Pronto. Novo detector em {target}. Reinicie o VisionCore para usá-lo.")


if __name__ == "__main__":
    main()
