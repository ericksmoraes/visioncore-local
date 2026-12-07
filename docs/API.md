# API e webhooks

> A API REST (`/api/v1`) é a única parte do VisionCore acessível pela rede.
> Veja [DEPLOY.md](DEPLOY.md#acesso-pela-rede) para liberar o acesso.

## API
Documentação interativa em `http://127.0.0.1:8000/api/v1/docs`. Crie uma chave em **Sensores e API**
(ela aparece uma única vez) e envie no cabeçalho `X-API-Key` (ou `Authorization: Bearer`).

| Rota | O que faz |
| --- | --- |
| `GET /api/v1/plates?since_id=N` | Leituras novas desde a última consultada (ideal para sincronizar) |
| `GET /api/v1/plates?plate=ABC1D23` | Passagens de uma placa (antiga e Mercosul equivalentes) |
| `GET /api/v1/plates/{id}/crop.jpg` · `frame.jpg` | Imagens da leitura |
| `GET /api/v1/alerts` · `POST /api/v1/alerts/{id}/ack` | Alertas abertos e "ciente" |
| `GET/PUT /api/v1/authorized` · `DELETE /api/v1/authorized/{placa}` | Lista de acesso (criar/atualizar pela placa) |
| `GET /api/v1/cameras` · `/cameras/{id}/snapshot.jpg` | Câmeras (sem URL/senha) e imagem atual |
| `GET /api/v1/status` | Análise e conexão das câmeras |

Exemplo (PowerShell):
```powershell
Invoke-RestMethod http://127.0.0.1:8000/api/v1/plates?limit=5 -Headers @{ "X-API-Key" = "vc_..." }
```

## Webhooks
Em vez de consultar a API, outro sistema pode ser avisado na hora. O VisionCore envia `POST` em JSON
para a URL cadastrada, nos eventos escolhidos: `plate.read` (placa lida), `plate.alert` (não
autorizada/bloqueada/vencida) e `sensor.triggered`. Corpo:
```json
{"event": "plate.read", "sent_at": "...", "data": {"id": 42, "camera": "Cancela entrada", "plate": "ABC1D23",
 "access_status": "authorized", "alert": false, "confidence": 0.93, "created_at": "..."}}
```
O cabeçalho `X-VisionCore-Signature: sha256=<hex>` é o HMAC-SHA256 do corpo com o segredo do webhook.
Valide antes de agir (por exemplo, antes de abrir uma cancela):
```python
import hmac, hashlib
ok = hmac.compare_digest(assinatura, "sha256=" + hmac.new(SEGREDO.encode(), corpo, hashlib.sha256).hexdigest())
```
Cada envio tem até 3 tentativas (na hora, 2 s e 10 s depois); o resultado do último aparece na tela.

