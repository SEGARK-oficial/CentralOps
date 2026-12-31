# Edge-collectors (ingestão push)

Configs prontas de coletores de borda que recebem fontes **push** e encaminham ao
endpoint de ingestão do CentralOps (`POST /api/ingest/<stream>`), autenticado por
token de ingestão.

| Arquivo | Fonte | Ferramenta | Stream |
|---------|-------|-----------|--------|
| `vector-fortigate.toml` | Fortinet FortiGate (syslog) | Vector | `traffic` |
| `fluent-bit-windows-wec.conf` | Windows Event Log (WEC/WEF) | Fluent Bit | `security` |
| `docker-compose.edge.yml` | sobe o Vector do FortiGate | Docker Compose | — |

Passo a passo completo (criar integração, emitir token, validar) na
[documentação](https://docs.segark.com).

## Limites e reenvio

- Corpo de até 16 MiB (comprimido ou não) e 20.000 eventos por requisição. Há um
  proxy seu na frente? Libere o mesmo tamanho em `/api/ingest/` (no nginx,
  `client_max_body_size 16m`; o padrão de 1 MiB responde 413).
- Um `2xx` significa que o lote está gravado no tópico raw. Sem `2xx`, reenvie.

### `X-CentralOps-Batch-Id` (opcional, `POST /api/ingest/<stream>`)

Sem o cabeçalho, o id de dedupe de cada evento é o hash do conteúdo: duas linhas
idênticas viram um evento só. Com ele, o id vem de integração, stream, batch id e
posição no lote:

- linhas idênticas em posições diferentes continuam distintas;
- reenviar o **mesmo lote** (mesmo id, mesmos eventos, na mesma ordem) não
  duplica;
- use um id novo a cada lote (um UUID serve). Reusar o id com outro conteúdo faz
  os eventos serem descartados como duplicata.

Formato: 1 a 64 caracteres de `A-Z a-z 0-9 . _ -` (fora disso, `400`). A resposta
devolve o valor em `batch_id`. Nas rotas HEC, OTLP e Firehose o cabeçalho é
ignorado.

A deduplicação **não é garantia de entrega única**: a janela fica na memória do
`processor`, dura `RAW_DEDUPE_WINDOW_SECONDS` (1 h) e guarda até
`RAW_DEDUPE_WINDOW_MAX_IDS` (200.000) ids por partição, e se perde quando o
processo reinicia ou a partição muda de dono. Um reenvio fora disso é processado
de novo.

## Rápido (FortiGate)

```bash
CENTRALOPS_INGEST_URL="https://<host>/api/ingest/traffic" \
CENTRALOPS_INGEST_TOKEN="coi_<id>_xxxxx" \
docker compose -f compose/edge/docker-compose.edge.yml up -d
```

O token de ingestão é emitido na tela da integração (painel **Ingestão push**),
que também gera um snippet já preenchido. O Windows Event Log roda nativamente no
servidor coletor WEC (Fluent Bit), não em container.
