# Grades Service

Serviço Flask para armazenar notas por exame, caderno e questão e apresentar
os resultados dos alunos (D10–D13).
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

As rotas D10 e D12 só aceitam pedidos do Correction com
`Authorization: Bearer <GRADES_CORRECTION_SECRET>`. O Grades cria essa chave no
diretório temporário local e o Correction lê-a na mesma cópia do projeto.
Numa instalação distribuída, configura o mesmo segredo nos dois serviços.

As páginas D13 exigem uma identidade de aluno assinada pelo Proxy com
`GRADES_PROXY_SECRET`. Para listar as inscrições, o Grades usa
`ADMIN_PROXY_SECRET`; para resolver o caderno entregue, usa
`EXAM_PRESENCE_PROXY_SECRET`. Em execução local, o Proxy cria essas credenciais.
Em máquinas distintas, configura cada segredo partilhado nos serviços indicados
nos [contratos](../docs/contratos_servicos_parte2.md). Os endereços dos serviços
podem ser definidos por `GRADES_ADMIN_URL`, `GRADES_EXAM_PRESENCE_URL` e
`GRADES_CORRECTION_URL`.

A credencial do Log é gerada automaticamente em execução local. O serviço usa
`LOG_SERVICE_URL` (por omissão `http://127.0.0.1:5007`) para registar as consultas ao Admin, Exam Presence e
Correction. O Log recebe o identificador do aluno autenticado, que permanece
fora dos pedidos do Grades ao Correction.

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
mesma transação.

## Cálculo do resultado por caderno (D12)

`GET /internal/exams/{exam_id}/sheets/{sheet_id}/result`

A rota exige a mesma credencial `GRADES_CORRECTION_SECRET`. Devolve sempre o
estado calculado a partir das notas mais recentes guardadas para o caderno:

- Se faltar uma ou mais perguntas, devolve `status: "pending"`, a lista
  `missing_questions` e `total_grade: null`.
- Quando Q1–Q4 existem, devolve `status: "complete"`, uma lista
  `missing_questions` vazia e `total_grade` igual à soma das quatro notas.
  Uma nota zero conta como avaliada.

A soma é calculada a cada consulta, sem guardar um total derivado. Assim, uma
nova revisão de qualquer pergunta atualiza o resultado automaticamente. Um
total não representável como número finito devolve `422 grade_total_overflow`.
IDs fora do intervalo devolvem `400 invalid_request`; credenciais inválidas
devolvem `403`, e falta da credencial configurada devolve `503`.

## Estatísticas de cadernos corrigidos (E01)

`GET /internal/exams/{exam_id}/grade-stats` exige
`Authorization: Bearer <GRADES_CORRECTION_SECRET>` e devolve
`{"corrected_sheet_count": N}`. Cada caderno do exame conta uma vez quando
existem as quatro notas Q1–Q4; uma nota zero conta como nota guardada. A
consulta é somente de leitura. IDs inválidos devolvem `400 invalid_request`,
credenciais inválidas `403 forbidden` e segredo não configurado
`503 service_unavailable`.

O cálculo está implementado em D12. Para consultar resultados, o Grades lista
todas as inscrições devolvidas pelo Admin, associa cada exame à presença
confirmada no Exam Presence e mostra a classificação apenas quando tem as quatro
notas. Sem presença, indica que não há entrega registada; com correção
incompleta, indica as questões em falta.

## Resultados do aluno (D13)

`GET /results` apresenta as provas inscritas do aluno identificado pelo token
assinado do Proxy. O navegador não escolhe o `student_id` nem o `sheet_id`.
O resultado e o botão «Abrir PDF» só aparecem depois da publicação efetiva
no Correction e quando Q1–Q4 estão guardadas no Grades. A publicação é adiada
enquanto houver notas por sincronizar de cadernos regulares. Para cadernos com ocorrência por resolver é apresentado «Resultado indisponível», sem indicação do motivo. Dentro dos
sete dias após a publicação efetiva, o aluno pode pedir uma revisão do seu caderno se
as quatro correções estiverem disponíveis e ainda não existir um pedido.
Enquanto a revisão decorre, as notas publicadas continuam visíveis.

`GET /results/{exam_id}/resolution.pdf` volta a confirmar a inscrição e a
resolver a entrega pelo par `(exam_id, student_id)` no Exam Presence. Rejeita
`student_id` ou `sheet_id` na query string com `400 invalid_query`; um exame
não inscrito ou sem presença não dá acesso a um PDF. Antes de pedir a resolução
ao Correction, confirma que as quatro notas estão disponíveis.

O Correction devolve quatro páginas, uma por questão, com a página anonimizada
e a classificação e o comentário do professor numa coluna lateral. O PDF só é
servido depois de as quatro correções estarem avaliadas e sincronizadas com o
Grades. Os dados privados não são guardados em cache.

Quando a revisão está concluída, as quatro notas novas substituem as anteriores
no Grades numa única transação. Cada nota fica marcada como revista, o total é
recalculado com esses valores e o resultado identifica «Nota de revisão». O PDF
é pedido ao Correction com a versão correspondente à marca de revisão das notas. A revisão só é enviada depois de o PDF estar preparado, permitindo repetir uma confirmação perdida.

### Gravação atómica de uma revisão

`PUT /internal/exams/{exam_id}/sheets/{sheet_id}/review`

Exige `GRADES_CORRECTION_SECRET` e um objeto JSON com uma lista `grades` que
contenha exatamente uma nota não negativa e finita para cada questão de 1 a 4.
O Grades só aceita o lote se as quatro notas originais já existirem. A primeira
gravação incrementa a revisão de cada questão e marca as quatro como revistas
na mesma transação. Repetir um lote idêntico já aplicado devolve `204`; notas
incompletas dão `409 grades_incomplete` e um lote diferente após uma revisão
concluída dá `409 review_conflict`.

## Testes

Executar a partir da raiz; os testes usam uma base temporária e não dependem de
outros serviços:

```powershell
.\venv\Scripts\python.exe -m unittest grades_service.test_grades_app
```
