# Log Service

Implementa a API F01 para guardar eventos de acesso em SQLite e num ficheiro
de texto. F03 envia para esta API as chamadas do Exam Presence ao Proxy e ao
Admin e do Admin ao Printing. A instrumentação de entrada e saída própria do
Proxy pertence a F02.

## Executar

Na raiz do projeto:

```powershell
.\venv\Scripts\python.exe -m pip install -r log_service\requirements.txt
.\venv\Scripts\python.exe log_service\log_app.py
```

O serviço escuta em <http://127.0.0.1:5007>. Por omissão, cria
`log_service\log.sqlite` e acrescenta eventos a `log_service\events.log`.
`LOG_DATABASE_URL` e `LOG_TEXT_FILE` permitem escolher outros destinos.
Define `LOG_SERVICE_URL` e `LOG_SERVICE_SECRET` também no Exam Presence e no
Admin. Se o Log estiver indisponível, esses serviços emitem um aviso local e
continuam a operação; o evento não é tentado novamente.

## API F01

`POST /internal/events` exige `Authorization: Bearer <segredo>`. Define
`LOG_SERVICE_SECRET` no Log e nos serviços chamadores com o mesmo segredo.
Sem segredo configurado, responde `503`; credenciais ausentes ou incorretas
recebem `403`.

O JSON contém exatamente os cinco campos definidos no §2.7:

```json
{
  "client": "proxy",
  "server": "admin",
  "endpoint": {
    "method": "GET",
    "path": "/exams/42"
  },
  "user_id": "17",
  "resource": {
    "type": "exam",
    "id": "42"
  }
}
```

`user_id` e `resource` podem ser `null` quando não forem identificados.
Os IDs são textos decimais positivos. `endpoint.path` contém apenas o caminho,
sem query string ou fragmento. Corpos de pedido e dados sensíveis não são
aceites nem incluídos no registo.

Uma gravação bem-sucedida responde `201` com `{"event_id":"1"}`. O mesmo ID é
guardado na tabela `log_events` e na linha JSONL correspondente de `events.log`.
Pedidos inválidos recebem `400`; uma falha ao gravar o ficheiro recebe `503` e
a transação SQLite é revertida.

F03 regista as chamadas Exam Presence → Proxy/Admin e Admin → Printing
(`get_sheet_exam` e `print_exam`). O identificador do utilizador é `null`
quando o chamador não o disponibiliza; o número civil nunca é incluído. O POST
ao próprio Log é feito por um emissor explícito e não é instrumentado, evitando
recursão.

## Testes

```powershell
.\venv\Scripts\python.exe -m unittest log_service.test_log_app -v
```
