# VisionCore Local

Aplicação local para **cadastrar câmeras RTSP, desenhar a área de detecção** de cada uma e **reconhecer
placas brasileiras (LPR)**, veículos, pessoas e texto livre. Roda em um PC Windows, sem Docker, com
backend FastAPI + SQLite e interface web.

## Recursos

- Cadastro, teste (FFprobe) e snapshot de câmeras RTSP/RTSPS; grade ao vivo com 1 a 36 câmeras por tela
- **Área de detecção** em polígono, desenhada com o mouse; fora dela nada é processado
- **LPR em dois níveis**: detecção (YOLO ou OpenCV) e leitura (EasyOCR) com validação do formato
  brasileiro (`ABC1234` / `ABC1D23`)
- **Placas autorizadas** (liberadas, bloqueadas, com validade) e **alertas** na tela
- **Disparo da leitura** contínuo, por sensor externo (laço, barreira, botoeira) ou por movimento
- Veículo parado não gera leituras repetidas
- **Treinamento**: revisão de leituras, ajuste de caixas e exportação de dataset
- **GPU** (NVIDIA, Intel, AMD) na decodificação e, com CUDA, no YOLO e OCR
- **API REST** com chaves de acesso e **webhooks** assinados

## Stack

| Camada | Tecnologia |
|---|---|
| Backend | Python 3.12, FastAPI, SQLite |
| Visão computacional | OpenCV, YOLO (Ultralytics), EasyOCR, PyTorch (CUDA opcional) |
| Vídeo | FFmpeg / FFprobe |
| Interface | HTML, CSS e JavaScript estáticos |

## Estrutura

```
visioncore-local/
├── app/
│   ├── main.py           Aplicação FastAPI
│   ├── api_v1.py         API pública (/api/v1)
│   ├── vision/           Motor de detecção, placas, área (ROI) e assinatura
│   └── static/           Interface web
├── scripts/              Treino do detector de placas e utilitários de OCR
├── models/               Detector de placas treinado (plate.pt, não versionado)
├── requirements.txt
├── run.bat               Instala e inicia
└── .env.example
```

## Início rápido

```powershell
copy .env.example .env
.\run.bat
```

Acesse `http://127.0.0.1:8000`.

## Documentação

| Documento | Conteúdo |
|---|---|
| [docs/DEPLOY.md](docs/DEPLOY.md) | **Guia de implantação**: requisitos, instalação, `.env`, rede, GPU, backup |
| [docs/GUIA.md](docs/GUIA.md) | Uso: áreas, placas autorizadas, alertas, treinamento, sensores |
| [docs/API.md](docs/API.md) | API REST e webhooks |

> ⚠️ Uso em rede local. Não exponha o servidor à internet: para acesso remoto, use VPN.
