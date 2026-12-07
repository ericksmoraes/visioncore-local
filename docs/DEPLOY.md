# Guia de implantação — Windows (sem Docker)

O VisionCore roda **localmente em um PC Windows**, com Python, FFmpeg e SQLite. Não há servidor de banco
de dados nem contêineres.

## Sumário

1. [Requisitos](#requisitos)
2. [Instalação](#instalação)
3. [Configuração (`.env`)](#configuração-env)
4. [Acesso pela rede](#acesso-pela-rede)
5. [GPU](#gpu)
6. [Conexão com as câmeras](#conexão-com-as-câmeras-e-tempo-para-a-imagem-aparecer)
7. [Iniciar com o Windows](#iniciar-com-o-windows)
8. [Atualização e backup](#atualização-e-backup)
9. [Problemas comuns](#problemas-comuns)
10. [Checklist pós-implantação](#checklist-pós-implantação)

## Requisitos
- Windows 10/11, Python 3.12
- FFmpeg e FFprobe no PATH (ou caminhos no `.env`)
- Internet na primeira execução da análise: EasyOCR e YOLO baixam seus modelos uma vez

## Instalação
No PowerShell, na pasta do projeto:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip

# Opcional, só com GPU NVIDIA: instale o PyTorch com CUDA ANTES do requirements
# (escolha o comando certo em https://pytorch.org/get-started/locally/), por exemplo:
# .\.venv\Scripts\python.exe -m pip install torch torchvision --index-url https://download.pytorch.org/whl/cu124

.\.venv\Scripts\python.exe -m pip install -r requirements.txt
copy .env.example .env
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload
```

Acesse `http://127.0.0.1:8000`. O `run.bat` faz a instalação e inicia o servidor (equivale a `python -m app`, que lê endereço e porta do `.env`).

Bancos criados pela versão anterior são atualizados automaticamente na primeira execução.


## Configuração (`.env`)

Todas as opções estão comentadas em [`.env.example`](../.env.example). As principais:

| Variável | Padrão | Descrição |
|---|---|---|
| `VISIONCORE_HOST` | `127.0.0.1` | `0.0.0.0` libera a API `/api/v1` para a rede (a interface continua local) |
| `VISIONCORE_PORT` | `8000` | Porta HTTP |
| `VISIONCORE_DB` | `sqlite:///./visioncore.db` | Banco SQLite |
| `VISIONCORE_DATA` | `data` | Pasta dos quadros e recortes de placas |
| `FFMPEG_PATH` / `FFPROBE_PATH` | PATH | Caminho do FFmpeg, se não estiver no PATH |
| `VISIONCORE_OBJECT_MODEL` | `yolov8n.pt` | Detector de veículos/pessoas (baixado no primeiro uso) |
| `VISIONCORE_PLATE_MODEL` | `models\plate.pt` | Detector de placas treinado (opcional) |
| `VISIONCORE_HWACCEL` | `auto` | Decodificação por GPU: `auto`, `none`, `cuda`, `d3d11va`, `dxva2` |

## Acesso pela rede
Por padrão o VisionCore só aceita conexões do próprio computador. Para sensores e outros sistemas
chegarem até ele, no `.env`: `VISIONCORE_HOST=0.0.0.0` e reinicie pelo `run.bat` (o Windows pode
pedir para liberar o Python no firewall: permita só em **redes privadas**).

Mesmo assim, **a interface e as rotas internas continuam acessíveis só no próprio computador**. Pela
rede responde apenas `/api/v1`, com chave ou URL de sensor. Não exponha a porta à internet: use VPN
para acesso remoto.


## GPU
Abra **Sistema e GPU** para ver o que está ativo. São duas partes independentes:

**1. Captura (decodificação do vídeo das câmeras)**, feita pelo FFmpeg. É o que mais consome CPU.
No modo Automático, o VisionCore testa e usa, nesta ordem:
- `cuda`: NVIDIA (NVDEC). Precisa de driver NVIDIA atualizado e um FFmpeg com suporte a CUDA
  (builds "full" do gyan.dev ou do BtbN);
- `d3d11va`: qualquer GPU no Windows (NVIDIA, Intel integrada, AMD);
- `dxva2`: GPUs mais antigas.

Se a GPU não decodificar o vídeo de alguma câmera (ex.: H.265 em placa antiga), só aquela câmera
volta para a CPU, e a tela Sistema mostra o motivo. Para conferir que a GPU está trabalhando: na
tela Sistema (NVIDIA mostra o uso do "Decodificador de vídeo") ou no Gerenciador de Tarefas do
Windows → Desempenho → GPU → "Video Decode".

**2. Processamento (detecção YOLO e leitura OCR)**, feito pelo PyTorch. Usa a GPU NVIDIA se o
PyTorch instalado tiver CUDA (veja Instalação), em meia precisão (FP16) para ser mais rápido.
A tela Sistema avisa se há GPU NVIDIA mas o PyTorch instalado é só para CPU.

## Conexão com as câmeras e tempo para a imagem aparecer
O VisionCore mantém **uma única conexão por câmera**, compartilhada pelo vídeo ao vivo, snapshot,
Área de detecção e análise. Ela continua aberta por 90 s após o último uso
(`VISIONCORE_STREAM_LINGER`), então trocar de tela ou recarregar a página mostra a imagem na hora.
Se a câmera cair, a conexão é refeita sozinha.

A primeira abertura (câmera ainda desconectada) depende da câmera: o vídeo só pode ser
decodificado a partir de um **quadro-chave (I-frame)**, e muitas câmeras enviam um a cada 2 a 4 s,
ou mais de 10 s com "H.264+ / H.265+ / Smart Codec". Enquanto isso, a tela mostra a última imagem
conhecida. Para abrir mais rápido, no painel da câmera:
- defina o **intervalo de I-frame (GOP)** igual ao FPS (ex.: 15 FPS → I-frame 15), ou seja, 1 por segundo;
- desative **H.264+/H.265+/Smart Codec** no stream usado pelo VisionCore.

Com a análise ativa, as câmeras analisadas ficam conectadas continuamente (decodificação em
segundo plano, ~1 núcleo de CPU a cada 2–4 câmeras 1080p, conforme o processador).


## Iniciar com o Windows

O `run.bat` instala as dependências e inicia o servidor. Para subir junto com o Windows, crie uma tarefa
no **Agendador de Tarefas**:

1. *Criar Tarefa…* → aba **Geral**: marque *Executar estando o usuário conectado ou não*
2. Aba **Disparadores**: *Ao iniciar o sistema*
3. Aba **Ações**: *Iniciar um programa* → `C:\caminho\visioncore-local\run.bat`,
   com *Iniciar em* apontando para a pasta do projeto
4. Aba **Configurações**: desmarque *Parar a tarefa se ela for executada por mais de…*

## Atualização e backup

```powershell
git pull
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Bancos de versões anteriores são atualizados automaticamente na primeira execução.

Faça backup, com o servidor parado, de:

| Item | Conteúdo |
|---|---|
| `visioncore.db` | Câmeras (inclusive credenciais RTSP), áreas, placas, autorizações e leituras |
| `data/` | Quadros e recortes das placas |
| `models/plate.pt` | Detector de placas treinado, se houver |
| `.env` | Configuração local |

## Problemas comuns
O motivo de cada falha aparece embaixo da câmera e no console do servidor (com usuário e senha
mascarados). Exemplos:

| Mensagem | O que verificar |
| --- | --- |
| `Server returned 404 Not Found` | Caminho do stream errado (a parte depois de `:554/`) |
| `Server returned 401 Unauthorized` | Usuário ou senha da câmera |
| `Connection refused` | IP ou porta errados, ou serviço RTSP desligado na câmera |
| `Sem imagem da câmera em 15 s` | Câmera parou de enviar vídeo; rede instável |
| Grade lenta, quadros/s baixos na tela Sistema | CPU no limite: ative a GPU, use grade maior (menos quadros/s) ou reduza `VISIONCORE_PREVIEW_WIDTH` |

## Notas
- Uso local de desenvolvimento. Não exponha o servidor à internet ou a redes não confiáveis.
- Credenciais RTSP ficam no SQLite local; use uma conta de câmera com privilégios mínimos.
- Cada stream ao vivo e cada captura da análise abrem uma conexão RTSP. Câmeras simples aceitam
  poucas conexões simultâneas (2 a 4); se a imagem cair, reduza streams abertos ou aumente o intervalo.
- Quadros e recortes das placas ficam em `data/plates/`. "Limpar esta lista" na aba Placas apaga
  leituras e imagens.
- Em CPU, cada ciclo pode levar alguns segundos por câmera. Com várias câmeras, use intervalo
  maior ou GPU.

## Checklist pós-implantação

- [ ] `http://127.0.0.1:8000` abre a interface
- [ ] Câmeras cadastradas e testadas (FFprobe)
- [ ] Área de detecção desenhada em cada câmera
- [ ] Primeira análise executada (modelos EasyOCR/YOLO baixados)
- [ ] GPU reconhecida na tela **Sistema e GPU** (se houver)
- [ ] Se a API for usada pela rede: `VISIONCORE_HOST=0.0.0.0`, firewall só em redes privadas e chave de API criada
- [ ] Rotina de backup do `visioncore.db` e da pasta `data/`
