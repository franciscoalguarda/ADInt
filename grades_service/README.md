# Grades Service

Serviço Flask da D10 para armazenar notas por exame, caderno e questão.
Usa uma base de dados SQLite própria, criada automaticamente em
`grades.sqlite`; não acede à base de dados do Correction.

## Executar

Na raiz do projeto, instalar dependências e iniciar o serviço:

```powershell
.\venv\Scripts\python.exe -m pip install -r grades_service\requirements.txt
.\venv\Scripts\python.exe grades_service\grades_app.py
```

O serviço escuta em <http://127.0.0.1:5006>. Para escolher outra base de dados,
define `GRADES_DATABASE_URL` antes de o iniciar.

## Autenticação

A rota interna só aceita pedidos autenticados do Correction através de
`Authorization: Bearer <segredo>`. Numa execução local, o Grades cria uma chave
aleatória no diretório temporário e o Correction lê-a a partir da mesma cópia
do projeto. Para serviços em máquinas distintas, configura o mesmo
`GRADES_CORRECTION_SECRET` nos dois serviços. Se a chave estiver indisponível,
o endpoint responde `503`. Uma credencial ausente ou incorreta recebe `403`.

## API D10

`PUT /internal/exams/{exam_id}/sheets/{sheet_id}/questions/{question_number}/grade`

Os IDs de exame e caderno têm de ser inteiros positivos de 64 bits. O número
da questão tem de estar entre 1 e 4. Envia JSON com exatamente estes campos:

```json
{
  "grade": 12.5,
  "revision": "3"
}
```

`grade` tem de ser um número finito não negativo; `revision` tem de ser uma
string decimal positiva de 64 bits. A chave persistida é
`(exam_id, sheet_id, question_number)`.

| Resultado | Resposta |
| --- | --- |
| Nova nota, revisão mais recente, repetição idêntica ou revisão antiga | `204 No Content` |
| Mesma revisão com nota diferente | `409` com `{"error":"revision_conflict"}` |
| Pedido inválido | `400` com `{"error":"invalid_request"}` |
| Credencial inválida | `403` com `{"error":"forbidden"}` |
| Segredo não configurado | `503` com `{"error":"service_unavailable"}` |

O serviço serializa gravações SQLite e aplica a comparação e atualização na
mesma transação. As estatísticas e os resultados pertencem a tarefas posteriores.

## Testes

Executar a partir da raiz; os testes usam uma base temporária e não dependem de
outros serviços:

```powershell
.\venv\Scripts\python.exe -m unittest grades_service.test_grades_app
```
