# Guia de uso e configuração

> Como usar o VisionCore no dia a dia: áreas de detecção, placas autorizadas, alertas, treinamento,
> sensores e câmeras. Para instalar, veja [DEPLOY.md](DEPLOY.md).

## Fluxo de uso
1. **Câmeras**: cadastre a câmera e teste a conexão.
2. **Área de detecção**: escolha a câmera, capture uma imagem e desenhe a área
   (clique para adicionar pontos; arraste pontos ou a área inteira; clique numa borda para inserir
   um ponto; botão direito remove). Marque os tipos de detecção e salve.
3. **Eventos OCR/LPR**: escolha o intervalo e clique em "Iniciar análise".
4. **Treinamento**: revise as leituras. Use "Aproximar da placa" para ajustar a caixa com precisão.

## Placas autorizadas e alertas
Cada leitura válida é comparada com a lista **no momento da passagem** e guarda o resultado:

| Situação | Quando | Alerta |
| --- | --- | --- |
| Autorizada | Placa liberada, ativa e dentro da validade | Não |
| Não autorizada | Placa fora da lista (ou cadastro inativo) | Sim |
| Bloqueada | Placa cadastrada como bloqueada | Sim |
| Fora da validade | Liberada, mas a data está fora do período | Sim |
| Leitura incompleta | O texto lido não tem formato de placa | Não (vai para o Treinamento) |

- A forma antiga e a Mercosul da mesma placa são equivalentes: cadastrar `ABC1234` também
  libera `ABC1C34`.
- O alerta pode ser desligado por câmera, em Área de detecção.
- Pelo próprio alerta dá para marcar "Ciente" ou "Autorizar placa" (entra na lista sem dados;
  complete depois em Placas autorizadas).
- Os avisos na tela podem sair sozinhos (Eventos → "Avisos somem após": 5 s a 1 min, padrão 10 s).
  Sair da tela **não** marca como ciente: o alerta continua no contador do menu e em Eventos.
  Com o mouse sobre o aviso, o tempo pausa; o × fecha sem marcar ciente. Por padrão, placas
  **bloqueadas** ficam até você fechar. A escolha fica salva neste navegador.
- Corrigir uma leitura no Treinamento recalcula a situação de acesso dela.
- Mudanças na lista não reescrevem leituras antigas: o histórico mostra a situação daquela hora.
  A tela Placas reconhecidas mostra a situação de **hoje**.
- O CSV usa `;`, aceita datas `dd/mm/aaaa` e atualiza placas já existentes. Arquivos salvos pelo
  Excel (UTF-8 ou ANSI) são aceitos.

## Detecção de placas: como o sistema escolhe o método
| Situação | Detecção de placa |
| --- | --- |
| Existe `models/plate.pt` (ou `VISIONCORE_PLATE_MODEL`) | YOLO de placas. Leituras fora do padrão vão para revisão. |
| Sem modelo de placas | Busca clássica em OpenCV, restrita aos veículos detectados pelo YOLO quando houver. Só registra leituras que passam na validação do formato brasileiro. |

O método clássico funciona razoavelmente com câmera bem posicionada (placa grande, de frente),
mas gera mais candidatos falsos e perde placas em ângulo. Um detector treinado com imagens das
suas próprias câmeras é o caminho para precisão real.

## O que o sistema aprende no Treinamento
- **Correções de caractere**: quando o OCR lê sistematicamente um dígito onde deveria haver letra
  (ou o contrário), a correção passa a ser aplicada sozinha depois de 2 ocorrências iguais.
- **Falsos positivos**: regiões marcadas como "não é placa" passam a ser ignoradas naquela câmera
  (mesma posição na imagem). Útil para placas de sinalização, adesivos e letreiros fixos.
- **Isso não treina o modelo visual.** Para isso:
  1. Revise algumas centenas de leituras, de horários e câmeras variados.
  2. Clique em "Exportar dataset" (gera imagens e rótulos no formato YOLO, mais os recortes com texto).
  3. Descompacte e rode: `python scripts/train_plate_detector.py caminho\detector\data.yaml`
  4. O melhor modelo é copiado para `models/plate.pt`. Reinicie o servidor.

Quadros com leituras ainda pendentes ficam fora da exportação, para não ensinar o detector
com placas sem rótulo.

## Testar sem câmera
```powershell
.\.venv\Scripts\python.exe scripts\ler_placa.py C:\fotos\carro.jpg
```
Mostra as placas encontradas e grava `carro_resultado.jpg` com as caixas.

## Validação das placas (contra falsos positivos)
Por padrão cada câmera usa a **validação rigorosa** (Área de detecção → Validação das placas):
- o texto lido precisa ter **exatamente 7 caracteres** (o hífen da placa antiga é aceito), sem
  procurar placas "dentro" de textos maiores como letreiros e adesivos;
- precisa seguir o padrão posição a posição: **antiga LLL-NNNN** ou **Mercosul LLLNLNN**;
- no máximo **1 caractere** pode ser corrigido (ex.: O→0); se precisar de mais, é descartado;
- confiança mínima do OCR de 50%;
- quando a imagem tem cor, a **faixa azul do Mercosul** decide o 5º caractere (letra no Mercosul,
  número na antiga), justamente onde o OCR mais confunde B/8, O/0, I/1. Sem cor (infravermelho
  noturno) ou com lataria azul encostada na placa, a cor não opina e vale só o texto;
- placas de moto (duas linhas) são lidas na ordem certa.

A tela mostra quantas leituras foram descartadas e o motivo da última, para acompanhar o efeito.
O modo flexível (desmarcando a opção) volta ao comportamento anterior, útil só para coletar
amostras difíceis para o Treinamento.

Placas antigas aparecem como **ABC-1234** na interface; no banco e na API (`plate`) ficam sem
hífen, para buscas e lista de acesso funcionarem com qualquer forma. A API e os webhooks também
trazem `plate_display` já formatado.

## Câmeras traseiras ou distantes (placas pequenas)
Quanto menor a placa na imagem, mais difícil detectar e ler. Em **Área de detecção → Placas pequenas**:
- **Zoom para leitura** (1×, 1,5×, 2×, 3×): amplia a área antes de procurar placas. Com o detector
  YOLO, ele examina a imagem em resolução maior (640 px × zoom, até 1920); no detector clássico,
  a imagem é ampliada. Custa mais processamento: use só nas câmeras que precisam.
- **Usar a resolução máxima da câmera**: lê no tamanho original (ex.: 2560 px numa câmera 5 MP)
  em vez de reduzir para 1920 px. A grade ao vivo continua usando a prévia leve.
- **Testar leitura agora**: lê a imagem do momento e mostra a imagem com as caixas, o recorte
  ampliado de cada placa, o texto lido, o tamanho da placa em pixels e o resultado (registrada,
  descartada e por quê). Use para calibrar o zoom. O mesmo teste está no botão **Ler agora** de
  cada câmera, e funciona mesmo com a análise parada; o que ele encontra é registrado normalmente.

Abaixo de ~22 px de altura, a leitura fica difícil mesmo com zoom digital. **O zoom óptico da
câmera é sempre melhor**: câmeras com lente motorizada (como a Honeywell HC30WB5R2, 2,8–12 mm)
podem aproximar pelo próprio painel da câmera, e a placa ganha detalhes reais, não pixels ampliados.

**Reprocessar** (em Eventos e no Treinamento) refaz a detecção e a leitura no quadro guardado de uma
leitura, com o zoom atual da câmera. Útil para corrigir leituras feitas antes de ajustar o zoom.

Na câmera ampliada (clique duplo na grade), a **roda do mouse aproxima** a imagem e arrastar move;
com zoom, o navegador passa a receber a imagem em resolução completa para ver detalhes.

## Placa repetida (veículo parado)
Cada câmera acompanha as placas presentes na área para não registrar o mesmo veículo parado
várias vezes. **Quem decide se é o mesmo veículo é o OCR**, não a posição: numa cancela todos os
carros param no mesmo lugar.
- A leitura só é poupada quando a mesma placa foi vista **sem interrupção** (na análise anterior,
  há no máximo 3 s) e a imagem está praticamente igual. Mesmo assim, ela é relida a cada 5 s.
- Se aparece no mesmo lugar uma placa com **texto diferente**, é outro veículo: novo registro.
- **Considerar que o veículo saiu após N s sem ver a placa** (padrão 30 s): depois disso, a mesma
  placa volta a gerar registro.
- **Com o veículo parado, registrar de novo a cada N min** (padrão 0 = nunca).

A tela Eventos mostra a **permanência** (quanto tempo a placa ficou e quantas vezes foi vista).
"Não é placa" no Treinamento ignora, naquela região, só **o mesmo texto** (ou leituras fora do
padrão): uma placa real diferente que pare ali é registrada normalmente.

### Diagnóstico
**Sistema e GPU → Atividade da análise por câmera** mostra, para cada câmera: última análise,
leituras de OCR, leituras poupadas, novos registros, descartadas (com o motivo da última),
ignoradas por "não é placa" e as placas na área agora. Se a análise ficar mais de 60 s sem
completar um ciclo, aparece um aviso em Eventos e em Sistema.

## Quando analisar: contínuo, sensor ou movimento
Em **Área de detecção → Quando analisar**, cada câmera escolhe:
- **Contínuo**: a cada intervalo definido ao iniciar a análise (como antes);
- **Sensor externo**: só quando um sensor ligado a ela é acionado, por N segundos após o pulso
  (ou enquanto estiver "ligado"). A câmera fica conectada, então a imagem já está pronta no disparo;
- **Movimento na área**: compara quadros reduzidos dentro da área desenhada e só lê placas quando
  algo se move. Gasta pouca CPU e funciona como um sensor por software. A tela mostra o movimento
  medido em tempo real para ajustar a sensibilidade.

Durante um disparo, a câmera é analisada a cada 1 s. A análise precisa estar ligada (tela Eventos);
o VisionCore lembra se ela estava ligada e a retoma sozinho ao reiniciar o computador.

## Sensores
Em **Sensores e API**, crie um sensor e escolha as câmeras que ele dispara. Cada sensor recebe uma URL:

```
http://IP_DO_VISIONCORE:8000/api/v1/sensors/trigger/<código>              (pulso)
http://IP_DO_VISIONCORE:8000/api/v1/sensors/trigger/<código>?state=on     (ligado)
http://IP_DO_VISIONCORE:8000/api/v1/sensors/trigger/<código>?state=off    (desligado)
```

Aceita GET ou POST, sem chave de API: o código na URL é a senha do sensor ("Gerar nova URL" invalida
a anterior). Funciona com qualquer coisa que faça uma requisição HTTP:
- **laço indutivo / barreira / botoeira** ligados a um módulo de entrada com rede (Shelly, ESP32,
  controladora de acesso) configurado para chamar a URL;
- **evento da própria câmera** (detecção de movimento ou entrada de alarme), se ela permitir
  notificação HTTP;
- **outro sistema**, pela API com chave: `POST /api/v1/sensors/{id}/trigger`.


## Muitas câmeras ao vivo
Todo o vídeo chega ao navegador por **uma única conexão (WebSocket)**, então não há limite
fixo de câmeras: escolha a grade (1 a 36 por tela) e navegue pelas páginas (setas ← → do teclado).
Só a página visível recebe vídeo; com a aba do navegador oculta ou outra tela aberta, nada é enviado.

Cada câmera gera duas imagens a partir da mesma conexão:
- **prévia** para a grade: 960 px, até 8 quadros/s (reduzidos automaticamente para 6, 4 ou 2
  em grades de 9, 16 ou 25+ câmeras);
- **completa** para leitura de placas e snapshot: até 1920 px, 3 quadros/s.

O limite prático é o computador: cada câmera conectada é decodificada continuamente. Na CPU,
um processador comum aguenta algo como 6 a 12 câmeras 1080p; com decodificação na GPU, dezenas.

