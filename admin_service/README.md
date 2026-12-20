# Admin Service

Aplicação Flask independente para agendar exames, inscrever alunos por disciplina ou por CSV,
consultar inscrições e pedir a impressão das folhas de resolução.
Implementa AD_1–AD_3 e serve a página do aluno (ST_1) através do Proxy.

## Executar

Na raiz do projeto, com o ambiente virtual `venv`:

```powershell
.\venv\Scripts\python.exe -m pip install -r admin_service\requirements.txt
.\venv\Scripts\python.exe admin_service\as_app.py
```

Abrir <http://127.0.0.1:5002>. A base de dados SQLite é criada automaticamente
em `admin_service/admin.sqlite` e pertence exclusivamente a este serviço.

## Configuração

- `ADMIN_DATABASE_URL`: ligação SQLAlchemy à base de dados.
- `ADMIN_PRINTING_RPC_URL`: endereço XML-RPC do Printing Service;
  por omissão, `http://127.0.0.1:5003`.
- `ADMIN_PROXY_URL`: endereço do Proxy para consultar o catálogo e a elegibilidade.
  Por omissão, `http://127.0.0.1:5000`.
- `ADMIN_PROXY_SECRET`: credencial interna para as consultas do Admin ao Proxy e
  para autorizar as páginas e ações web encaminhadas pelo Proxy e abrir a página «As minhas provas». Quando os dois serviços correm
  localmente a partir da mesma cópia do projeto, o Proxy cria a credencial no
  diretório temporário e o Admin lê-a. Em máquinas distintas, configura o
  mesmo valor nos dois serviços.
- `LOG_SERVICE_URL`: endereço do Log Service, por omissão
  `http://127.0.0.1:5007`.
- `LOG_SERVICE_SECRET`: credencial partilhada com o Log Service, gerada
  automaticamente em execução local. O Admin regista
  as consultas XML-RPC `get_sheet_exam` e `print_exam`, as consultas ao Proxy e
  aos serviços do dashboard. O ator autenticado é obtido do cabeçalho assinado
  de auditoria. Se a recolha falhar, o Admin avisa no seu log local e continua.
- `ADMIN_EXAM_PRESENCE_URL`, `ADMIN_CORRECTION_URL` e `ADMIN_GRADES_URL`:
  endereços dos serviços consultados para as estatísticas E01. Por omissão,
  usam `http://127.0.0.1:5005`, `http://127.0.0.1:5004` e
  `http://127.0.0.1:5006`, respetivamente.
- `EXAM_PRESENCE_PROXY_SECRET`, `CORRECTION_PROXY_SECRET` e
  `GRADES_CORRECTION_SECRET`: credenciais partilhadas para as consultas de
  estatísticas. O Exam Presence e o Correction usam as respetivas credenciais
  também nas APIs internas de exames do Admin. Em execução local, o Admin lê os ficheiros de chave criados
  pelos serviços no diretório temporário comum. Em máquinas distintas, define
  as mesmas credenciais nos serviços indicados.

Para testar ST_1, inicia sessão como aluno no Proxy em <http://127.0.0.1:5000>.

## Cotações por exame

Cada exame guarda quatro cotações positivas, de `question_1_max_grade` a
`question_4_max_grade`. O enunciado fixa quatro perguntas. A escolha da escala
por exame é uma decisão do grupo. A propriedade `Exam.max_grade` calcula o
máximo a partir das cotações guardadas.

Em **Agendar exame**, a secção **Cotação do exame** começa com 20 valores
distribuídos igualmente. Se mudares a classificação máxima para 100, cada
pergunta passa a valer 25. Para editar as quatro cotações, desmarca
**Distribuir igualmente pelas perguntas**. A página mostra o total em tempo
real e indica quanto falta atribuir ou quanto ultrapassa o máximo.

Ao voltares ao modo personalizado na mesma página, recuperas as cotações
que tinhas introduzido. Se o servidor devolver o formulário com um erro,
mantém a distribuição submetida. A alternância e o cálculo em tempo real
usam JavaScript. O Admin volta a validar os dados em `POST /exams/schedule`.

| Campos enviados além da disciplina e dos horários | Resultado |
| --- | --- |
| Nenhum | 20 valores, com 5 por pergunta. |
| Apenas `max_grade=100` | 25 pontos por pergunta. |
| `max_grade=200` e as quatro cotações 40, 60, 30 e 70 | O exame guarda as quatro cotações indicadas. |
| `max_grade=200` e as quatro cotações 40, 60, 30 e 65 | O formulário apresenta um erro e o exame fica por criar. |

O Admin aceita ponto ou vírgula decimal e verifica a soma antes da gravação.
O Admin guarda as cotações. O Correction consulta os limites ao abrir e
guardar uma correção. A validação adicional no Grades fica para o passo seguinte.

### Consultar as cotações por REST

Para verificar a API interna em desenvolvimento, agenda um exame e substitui
`42` pelo identificador apresentado na lista de exames. Usa a variável
`CORRECTION_PROXY_SECRET` configurada com a credencial do Correction.

```powershell
Invoke-RestMethod -Uri 'http://127.0.0.1:5002/internal/exams/42' -Headers @{Authorization = "Bearer $env:CORRECTION_PROXY_SECRET"} | ConvertTo-Json
```

Uma prova de 200 pontos com distribuição personalizada pode devolver o seguinte JSON.

```json
{
  "exam_id": "42",
  "exam_date": "2027-01-20T10:00:00+00:00",
  "course_id": "7",
  "course_name": "Matemática A",
  "max_grade": 200.0,
  "question_max_grades": {"1": 40.0, "2": 60.0, "3": 30.0, "4": 70.0}
}
```

Para a pergunta 2, a chave `"2"` indica o limite de 60 pontos. Um exame
inexistente ou um ID inválido devolve HTTP 404 com `{"error":"exam_not_found"}`.
A listagem `GET /internal/exams` fornece a identificação, as datas de início, fim e fecho de presenças e a disciplina de cada exame.

## Estatísticas e dashboard por exame (E01/E02)

`load_exam_statistics(exam_id)` agrega a contagem local de inscrições com as
contagens de presenças, PDFs completos, PDFs assinalados para revisão e
cadernos corrigidos, consultadas no Exam Presence, Correction e Grades. A
contagem `missing_pages_pdf_count` cobre PDFs com páginas em falta ou outro
problema da digitalização que exija revisão. O helper devolve `exam_id`,
`enrolled_count`, `present_count`,
`complete_pdf_count`, `missing_pages_pdf_count`, `corrected_sheet_count` e
`unavailable_sources`. Se uma fonte estiver indisponível, a respetiva contagem
fica `null` e o serviço é identificado em `unavailable_sources`; não se
confunde indisponibilidade com uma contagem zero.

O dashboard (`/dashboard`, também acessível pelo Proxy em
`/admin/dashboard`) mostra uma linha por exame, inclusive quando não há
inscrições ou outros registos. As cinco métricas aparecem como contagens e
qualquer valor indisponível é apresentado como tal na respetiva coluna.
`PDFs por rever` inclui páginas em falta e outros problemas de digitalização
que exigem revisão. Ao carregar a página, o Admin obtém as inscrições por
exame localmente e faz uma consulta agregada a cada uma das três fontes,
independentemente do número de exames. Cada consulta remota tem um tempo limite
de cinco segundos e o Proxy espera até 30 segundos pelo dashboard.

## Páginas e endpoints

| URL | Métodos | Função |
| --- | --- | --- |
| `/` | GET | Cartões de resumo, atalhos e guia de agendamento, inscrição e impressão. |
| `/dashboard` | GET | E02: estatísticas por exame e indicação das contagens indisponíveis. |
| `/exams/schedule` | GET, POST | AD_1: agendar um exame. |
| `/exams` | GET | Listar exames e aceder às ações de inscrição e impressão. |
| `/internal/exams/<exam_id>` | GET | Consultar os dados de um exame e as cotações das quatro perguntas em JSON. |
| `/exams/success` | GET | Confirmar o agendamento e apresentar a listagem de exames. |
| `/exams/<exam_id>/enroll` | GET, POST | AD_2. Inscrição rápida por disciplina e importação por CSV. |
| `/enrollments` | GET | ST_1: listar inscrições e respetivos exames. |
| `/enrollments/success` | GET | Confirmar a inscrição e apresentar a listagem. |
| `/exams/<exam_id>/order-printing` | POST | AD_3: pedir a impressão por XML-RPC. |
| `/exams/<exam_id>/printed.pdf` | GET | Obter o PDF do Printing por XML-RPC e apresentá-lo ao administrador pelo Proxy. |
| `/exams/printing/success` | GET | Confirmar o pedido de impressão e apresentar os exames. |

A página inicial apresenta as contagens reais de exames e inscrições, cartões
para as ações principais e um guia das três etapas de preparação de um exame.
O dashboard lista todos os exames; sem exames, informa que não há dados para
apresentar.

Na lista de exames, **Abrir PDF** permite consultar o caderno impresso sem
acesso direto ao Printing. Se ainda não houver impressão, devolve `404`; uma
falha do Printing devolve `503` e uma resposta inválida devolve `502`.

Os erros de agendamento e inscrição mantêm o utilizador no formulário.
Os campos de agendamento são preservados; no CSV, é necessário selecionar
novamente o ficheiro. Os erros de impressão apresentam a listagem de exames
na resposta ao POST, com as ações disponíveis para tentar novamente.

Após sucesso, há um redirecionamento para a rota de confirmação correspondente.
Na inscrição, `count` indica o número de novas inscrições, sem contar duplicados.
Se todos os alunos já estiverem inscritos, a confirmação informa que não foram
adicionados novos alunos (`count=0`). As confirmações permanecem após atualizar,
podem ser abertas diretamente e não repetem a operação. As rotas normais
das listagens não apresentam mensagens de sucesso.

## Validação e dados

O agendamento exige uma unidade curricular com até 200 caracteres, uma data e
hora de início futuras e uma data e hora de fecho das inscrições. Os horários são
interpretados ao minuto em `Europe/Lisbon`. O fecho pode ser no dia do exame ou
num dia anterior e tem de ocorrer antes do início da prova. A hora de início e o
prazo aparecem na listagem de exames. A base de dados gera o ID do exame. IDs de
exame inexistentes ou fora do intervalo positivo de 64 bits devolvem HTTP 404.

A partir do instante de fecho, a listagem deixa de mostrar a ação de inscrição
e a rota de inscrição devolve HTTP 409. O servidor volta a verificar o prazo
na transação de escrita das inscrições. O campo `date` guarda o dia e a hora de início,
e `enrollment_deadline` é obrigatório. Para testar uma alteração ao esquema,
para os serviços, executa `python clean.py --databases-only` e volta a iniciá-los.
A impressão usa os alunos já inscritos e está disponível após o fecho e depois
do exame.

Na página do exame, **Inscrever alunos** consulta o User através do Proxy
e acrescenta os alunos associados à disciplina da prova que ainda não estejam
inscritos. A confirmação mostra quantas inscrições foram acrescentadas. Se a
consulta falhar, o formulário apresenta um erro e permite tentar novamente.

O ficheiro de inscrições deve ter extensão `.csv`, usar UTF-8 com ou sem BOM
e conter apenas uma coluna de identificação: `student_id` ou `student_identifier`.
Ficheiros que incluam ambas são rejeitados, mesmo que os valores coincidam.
Os cabeçalhos são normalizados
sem distinguir maiúsculas de minúsculas e devem ser únicos. Cada identificador
é um inteiro positivo até `9223372036854775807`. Colunas adicionais são aceites
quando declaradas no cabeçalho.

Para testar a partir de bases vazias, importa [test_users.csv](../user_service/test_users.csv)
no serviço de utilizadores. Agenda um exame com inscrições abertas e escolhe os
CSV da disciplina. Cada lote de Matemática A acrescenta alunos diferentes.

| Disciplina | Ficheiros para inscrição |
| --- | --- |
| Matemática A | [test_students.csv](test_students.csv) (6), [test_students_extra.csv](test_students_extra.csv) (6) e [test_students_more.csv](test_students_more.csv) (12). |
| Português | [test_students_portuguese.csv](test_students_portuguese.csv) (8). |
| Física e Química A | [test_students_physics.csv](test_students_physics.csv) (6). |

A coluna `student_name` identifica os alunos para quem lê o ficheiro. O Admin
usa `student_id` para registar a inscrição.

[test_students_eligibility.csv](test_students_eligibility.csv) serve para testar
a recusa de uma inscrição em Matemática A. O formulário apresenta a contagem de
quatro linhas com erros. O ficheiro `erros-inscricao.csv`, obtido pelo botão
**Descarregar relatório de erros**, identifica as linhas 3, 4, 6 e 7 e os seus
motivos. A inscrição é recusada por inteiro.

A importação consulta a elegibilidade no User através do Proxy, com o papel
`Student` e a disciplina do exame. Uma falha de ligação ou resposta inválida
devolve `503`. A presença de alunos inelegíveis devolve `422`, com a contagem e
um relatório descarregável em CSV com `linha`, `student_id` e `motivo`.
Para um lote válido, o Admin ignora IDs repetidos e alunos já inscritos no exame,
guardando apenas as novas inscrições. Um aluno inscrito noutro exame continua
a poder ser inscrito no exame selecionado. As novas inscrições são guardadas
numa única transação, que volta a verificar o prazo do exame.

Os modelos `Exam` e `Enrollment` estão em `admin_data.py`. As chaves estrangeiras
são ativadas em cada ligação SQLite para impedir inscrições em exames
inexistentes. A remoção direta de um exame elimina as respetivas inscrições.
O modelo contém os seguintes campos.

| Modelo | Campos |
| --- | --- |
| `Exam` | `id`, `date`, `course_id`, `course`, `enrollment_deadline` |
| `Enrollment` | `exam_id`, `student_id` |

## Impressão por XML-RPC

O agendamento consulta o catálogo do User através do Proxy. Define
`ADMIN_PROXY_SECRET` com o mesmo valor no Admin e no Proxy, e
`USER_PROXY_SECRET` com o mesmo valor no Proxy e no User.

O método `print_exam` recebe `exam_id` como texto decimal,
`exam_date` no formato `YYYY-MM-DD`, `course` com `course_id` e `course_name` e `student_ids` como
lista de textos decimais. Os IDs continuam a ser inteiros no SQLite; o texto
permite transportá-los sem o limite de 32 bits dos inteiros XML-RPC.

É necessário inscrever alunos antes de pedir a impressão. Falhas de comunicação,
erros XML-RPC e rejeições do pedido apresentam mensagens em português. Respostas
com XML inválido ou sem uma resposta XML-RPC válida também apresentam uma
mensagem de erro, sem provocar HTTP 500. Após sucesso, a aplicação apresenta
uma confirmação padrão. O PDF pode ser aberto na lista de exames do portal:
o Proxy chama o Admin, que o obtém do Printing por XML-RPC. O Printing gera uma
capa com `sheet_id:course_id` e quatro páginas de resposta com
`sheet_id:course_id:question_number` por aluno. A página própria do Printing é
de uso local. Consultar `printing_service/README.md` para executar esse serviço.

As chamadas XML-RPC usam um timeout de 30 segundos para as operações de rede,
tanto por HTTP como por HTTPS.

Inscrever alunos apenas guarda as inscrições, sem contactar o Printing Service.
A geração e a atualização do PDF exigem carregar em **Pedir impressão**. Se um PDF
com dois alunos tiver dez páginas e forem inscritos mais dois, mantém as dez
páginas até ao próximo pedido de impressão; nesse pedido, passa a vinte.
As folhas e os QR codes anteriores são preservados. Repetir um pedido sem
alterações mantém o mesmo PDF.

O Printing Service pode estar desligado durante a inscrição. Para gerar ou
atualizar o PDF, é necessário que esteja disponível quando se carrega em
**Pedir impressão**, mesmo depois da data do exame. Cada pedido usa as
inscrições atuais da base do Admin, incluindo após reiniciar o serviço.

Reiniciar ambos os serviços depois de atualizar o código.

## Testes

```powershell
.\venv\Scripts\python.exe -m unittest discover -s admin_service -v
```

Os testes usam bases de dados temporárias e simulam a comunicação XML-RPC.
A aplicação criada ao importar o módulo de testes usa uma base em memória,
sem criar nem modificar `admin_service/admin.sqlite`.
Verificam validações, importação atómica das novas inscrições, exclusão de duplicados,
contagem de novas inscrições, preservação dos campos, mensagens
sem cookies, confirmações, IDs de 64 bits e integridade das inscrições.
Também cobrem o fecho das inscrições ao minuto, a impressão após o exame e a
independência das inscrições face ao Printing. Os testes de integração entre
Admin e Printing estão em `printing_service/test_admin_printing.py` e são
executados com os testes do Printing Service.

No agendamento, o administrador escolhe duração e tolerância em minutos ou datas e horas diretas. A tabela Exam guarda date, end_date e close_attendance_date, pela ordem date < end_date <= close_attendance_date. A consulta de inscrição devolve o início e o prazo de presenças ao Exam Presence.
