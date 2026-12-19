# Log Service

Implementa a API F01 para guardar eventos de acesso em SQLite e num ficheiro
de texto. F03 envia para esta API as chamadas internas do Exam Presence, Admin,
Correction e Grades, incluindo a comunicação XML-RPC do Admin com o Printing.
A instrumentação de entrada e saída própria do Proxy pertence a F02.

## Executar

Na raiz do projeto:

```powershell
.\venv\Scripts\python.exe -m pip install -r log_service\requirements.txt
.\venv\Scripts\python.exe log_service\log_app.py
```

O serviço escuta em <http://127.0.0.1:5007>. Por omissão, cria
`log_service\log.sqlite` e acrescenta eventos a `log_service\events.log`.
`LOG_DATABASE_URL` e `LOG_TEXT_FILE` permitem escolher outros destinos.
A credencial partilhada pelo Log e pelos serviços chamadores é gerada
automaticamente na mesma cópia local do projeto. Para instalações em máquinas
distintas, podem definir-se `LOG_SERVICE_URL` e `LOG_SERVICE_SECRET`. Os módulos
`log_service/log_client.py` e `log_service/local_credentials.py` acompanham
os serviços chamadores. Se o Log
estiver indisponível, os serviços emitem um aviso local e continuam a operação.
O envio tem um tempo limite de um segundo e, após uma falha, os restantes eventos
do mesmo pedido no serviço são dispensados para limitar a latência.

## API F01

`POST /internal/events` exige `Authorization: Bearer <segredo>`. A credencial partilhada é obtida automaticamente em execução local.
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

O Proxy obtém o identificador do utilizador da sessão autenticada. O Correction
e o Grades usam os tokens de acesso existentes. Para os percursos do Admin e do
Exam Presence e as consultas internas ao Proxy, o cabeçalho `X-Log-Actor`
transporta o identificador assinado com `LOG_SERVICE_SECRET`, com validade de
dez minutos. Este cabeçalho destina-se exclusivamente à auditoria. O Grades
regista o identificador do aluno no Log sem o enviar ao Correction.
O identificador do utilizador é `null` quando o ator é desconhecido, por exemplo
antes da autenticação. O POST ao próprio Log fica excluído, evitando recursão.
Os pedidos internos autenticados ao Proxy são registados pelo chamador, uma vez.

## Testes

```powershell
.\venv\Scripts\python.exe -m unittest log_service.test_log_app -v
```
