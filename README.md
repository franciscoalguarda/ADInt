# ADInt — Projeto Parte 2 · Grupo 10

Sistema distribuído de gestão e correção de exames nacionais.
Cada serviço é uma aplicação Python independente, usa a sua própria base de
dados SQLite e pode ser iniciado separadamente.

## Executar

Na raiz do repositório, criar o ambiente virtual e instalar as dependências:

```powershell
python -m venv venv
.\venv\Scripts\python.exe -m pip install -r user_service\requirements.txt
.\venv\Scripts\python.exe -m pip install -r admin_service\requirements.txt
.\venv\Scripts\python.exe -m pip install -r printing_service\requirements.txt
.\venv\Scripts\python.exe -m pip install -r correction_service\requirements.txt
.\venv\Scripts\python.exe -m pip install -r grades_service\requirements.txt
.\venv\Scripts\python.exe -m pip install -r proxy_service\requirements.txt
.\venv\Scripts\python.exe -m pip install -r exam_presence_service\requirements.txt
.\venv\Scripts\python.exe -m pip install -r log_service\requirements.txt
```

Antes de iniciar o Proxy, o Exam Presence e o Grades, gerar uma chave local
**uma só vez** e copiar o valor apresentado para as três janelas de PowerShell.

```powershell
.\venv\Scripts\python.exe -c "import secrets; print(secrets.token_hex(32))"
```

Em cada uma dessas três janelas, substituir o texto entre aspas pelo mesmo valor.
Esta variável é válida apenas para a sessão atual.

```powershell
$env:EXAM_PRESENCE_PROXY_SECRET = "colar aqui a chave gerada"
```

Antes de iniciar o Log, o Proxy, o Admin e o Exam Presence, gerar outra chave
local e copiar o mesmo valor para as quatro janelas:

```powershell
.\venv\Scripts\python.exe -c "import secrets; print(secrets.token_hex(32))"
$env:LOG_SERVICE_SECRET = "colar aqui a chave gerada"
```

Na mesma cópia local do projeto, o Proxy cria as credenciais de ligação ao
User, ao Admin, ao Correction, ao Exam Presence e ao Grades. O Grades cria a
que partilha com o Correction. Para outras instalações, consultar os
[contratos entre serviços](docs/contratos_servicos_parte2.md).

Executar cada comando numa janela diferente a partir da raiz do projeto.
Usar as três janelas configuradas acima para o Proxy, o Exam Presence e o Grades.

```powershell
.\venv\Scripts\python.exe proxy_service\proxy_app.py
.\venv\Scripts\python.exe user_service\us_app.py
.\venv\Scripts\python.exe admin_service\as_app.py
.\venv\Scripts\python.exe printing_service\ps_app.py
.\venv\Scripts\python.exe grades_service\grades_app.py
.\venv\Scripts\python.exe correction_service\cs_app.py
.\venv\Scripts\python.exe exam_presence_service\ep_app.py
.\venv\Scripts\python.exe log_service\log_app.py
```

| Serviço | URL | Persistência |
| --- | --- | --- |
| Proxy | <http://127.0.0.1:5000> | `proxy_service\proxy.sqlite` |
| User Service | <http://127.0.0.1:5001> | `user_service\users.sqlite` |
| Admin Service | <http://127.0.0.1:5002> | `admin_service\admin.sqlite` |
| Printing Service | <http://127.0.0.1:5003> | `printing_service\printing.sqlite` |
| Correction Service | <http://127.0.0.1:5004> | `correction_service\corrections.sqlite` |
| Exam Presence Service | <http://127.0.0.1:5005> | `exam_presence_service\exam_presence.sqlite` |
| Grades Service | <http://127.0.0.1:5006> | `grades_service\grades.sqlite` |
| Log Service (F01–F03) | <http://127.0.0.1:5007> | `log_service\log.sqlite`, `log_service\events.log` |

### Testar a partir de outros dispositivos

O enunciado (§§1.4 e 2.8) define o Proxy como a entrada normal: os utilizadores
acedem ao Proxy, que autentica, verifica o papel e encaminha os pedidos. Os
serviços são internos; podem estar no mesmo computador ou distribuídos por
servidores diferentes. Na execução local, todos os serviços escutam em
`127.0.0.1`.

Para testar um telemóvel ou outro computador na mesma rede, mantém os serviços
no computador servidor e expõe apenas o Proxy na interface privada da LAN.
Na janela do Proxy, define o IP privado desse computador antes de o iniciar:

```powershell
$env:PROXY_HOST = "192.168.1.20"
.\venv\Scripts\python.exe proxy_service\proxy_app.py
```

Substitui o exemplo pelo IP real do servidor e permite no firewall apenas o
acesso dos dispositivos de teste à porta TCP `5000`. Não abras as portas dos
outros serviços (`5001`–`5007`) aos utilizadores regulares; mantêm-se em
`127.0.0.1`. A exceção prevista para o superutilizador é o User Service: se for
necessário aceder-lhe remotamente, restringe a porta `5001` ao dispositivo
desse utilizador. Se os serviços forem distribuídos por vários computadores,
usa uma rede privada e regras de firewall que permitam apenas as chamadas entre
serviços necessárias.

Quando o Proxy fica ligado apenas ao IP da LAN, configura também
`ADMIN_PROXY_URL` e `EXAM_PRESENCE_PROXY_URL` com esse endereço nos serviços
Admin e Exam Presence. Define `ADMIN_PROXY_SECRET` e
`EXAM_PRESENCE_PROXY_SECRET` com as mesmas credenciais internas usadas pelo
Proxy; sem isso, as chamadas de retorno desses serviços ao Proxy não funcionam.

Usa apenas uma rede de teste confiável e isolada: esta configuração usa HTTP,
pelo que credenciais e cookies de sessão não são cifrados em trânsito. Não
exponhas o servidor de desenvolvimento à Internet; uma instalação real precisa
de HTTPS e de um servidor WSGI de produção.

No telemóvel, abre `http://192.168.1.20:5000/login`, entra como Vigilante e
acede a **Registar presença**. O formulário usa a câmara do telemóvel para
fotografar o QR da capa ou permite escolher uma imagem da galeria, e envia os
dados pelo Proxy. A biblioteca JavaScript de leitura do QR é carregada de
jsDelivr; o telemóvel precisa de acesso à Internet para a obter. O enunciado
prevê este fluxo móvel (§2.6), não exige um scanner físico ligado ao computador.
O fluxo foi validado em Android Chrome: o QR foi lido, a presença foi registada
com resposta HTTP `201` e ficou uma única presença na base de teste. Os serviços
de aplicação continuaram no computador servidor; este ensaio valida o acesso ao
portal pelo Proxy, não a distribuição dos serviços por computadores diferentes.

Para preparar uma instalação local vazia, importar [as contas de teste](user_service/test_users.csv)
na consola do superutilizador em <http://127.0.0.1:5001/users/bulk-add>.
Administradores, professores, vigilantes e alunos entram pelo **[portal do Proxy](http://127.0.0.1:5000)**.

## Funcionalidades, páginas e endpoints

### Proxy e Exam Presence

O Proxy autentica o utilizador em `/login` através do User, guarda a sessão e
verifica a função ativa em cada pedido. As tabelas seguintes usam os caminhos
internos dos serviços. No portal, as páginas de gestão usam os prefixos
`/admin`, `/printing` e `/correction`. O aluno consulta as suas inscrições em
`/my-exams` e os resultados e resoluções em `/grades/results`.

O vigilante abre `/exam-presence/`, escolhe o exame, indica o número civil do
aluno e lê o QR da capa. O pedido `POST /exam-presence/api/presences` valida a
inscrição e o caderno. Uma repetição idêntica recupera o registo existente.

### User Service

Implementa SU_1–SU_3: listar utilizadores, adicionar um utilizador e importar
vários utilizadores de um CSV UTF-8. Os papéis permitidos são Administrator,
Professor, Exam invigilator e Student. As palavras-passe são guardadas como hashes.

| Endpoint | Métodos | Funcionalidade |
| --- | --- | --- |
| `/` | GET | Página inicial e navegação. |
| `/list_users` | GET | SU_1: listar utilizadores e papéis. |
| `/list_users/sucess` | GET | Listar utilizadores com confirmação de adição ou importação. |
| `/users/add` | GET, POST | SU_2: adicionar um utilizador. |
| `/users/bulk-add` | GET, POST | SU_3: importação atómica de utilizadores por CSV. |

Modelos SQLAlchemy em `user_service/user_data.py`: `User`, `Role` e a tabela
de associação `UserRoles` (`user_roles`). Esta estrutura normalizada suporta
mais do que um papel por utilizador.

### Admin Service

Permite agendar e listar exames, inscrever alunos por CSV ou por disciplina,
listar inscrições e pedir a impressão das folhas. A lista CSV de inscrições
deve conter a coluna `student_id` (ou `student_identifier`). O pedido de
impressão chama o Printing Service por XML-RPC.

| Endpoint | Métodos | Funcionalidade |
| --- | --- | --- |
| `/` | GET | Resumo de exames e inscrições, cartões de ação e guia de preparação. |
| `/dashboard` | GET | E02: cinco contagens por exame e indicação de fontes indisponíveis (via Proxy: `/admin/dashboard`). |
| `/exams/schedule` | GET, POST | AD_1: agendar um exame. |
| `/exams` | GET | Listar exames e aceder às ações de inscrição/impressão. |
| `/exams/success` | GET | Confirmar o agendamento de um exame. |
| `/exams/<exam_id>/enroll` | GET, POST | AD_2: inscrever alunos por CSV ou todos os alunos da disciplina. |
| `/enrollments` | GET | Listar inscrições para a administração. |
| `/internal/student-exams` | GET | ST_1: mostrar ao aluno as suas provas através do Proxy. |
| `/enrollments/success` | GET | Confirmar a inscrição de alunos. |
| `/exams/<exam_id>/order-printing` | POST | AD_3: enviar pedido XML-RPC. |
| `/exams/printing/success` | GET | Confirmar o pedido de impressão. |

Os modelos SQLAlchemy `Exam` e `Enrollment` estão em `admin_service/admin_data.py`.
`Exam` guarda `id`, `date`, `course_id`, `course`, `enrollment_deadline` e as
[cotações das quatro perguntas](admin_service/README.md#cotações-por-exame).
O campo `date` contém a data e a hora de início. A propriedade `max_grade`
calcula a classificação máxima pela soma das cotações.
`Enrollment` guarda `exam_id` e `student_id`.
Inscrever alunos apenas guarda as inscrições. A ação **Pedir impressão** gera
ou atualiza o PDF com todos os alunos inscritos nesse momento, através de
`print_exam` por XML-RPC.
As inscrições fecham à hora configurada, que pode ser no próprio dia desde que
seja anterior ao início do exame. Os pedidos de impressão continuam disponíveis
após o fecho.
O CSV aceita apenas uma coluna de identificação, `student_id`
ou `student_identifier`.

Para E01, o Admin agrega as inscrições locais e consulta as contagens de
presenças, digitalizações e cadernos corrigidos nos serviços correspondentes.
O dashboard E02 apresenta as cinco contagens numa linha por exame, incluindo
exames sem inscrições, e identifica cada fonte indisponível.

### Printing Service

Recebe `print_exam(exam_id, exam_date, course, student_ids)` por XML-RPC e
transporta os identificadores como texto decimal para suportar inteiros de
64 bits, mantendo-os como inteiros na base de dados. O argumento `course`
contém `course_id` e `course_name`. O serviço gera um único PDF com cinco páginas
por aluno. A capa usa `sheet_id:course_id` e as quatro questões usam
`sheet_id:course_id:question_number`. A página web
lista os exames impressos e disponibiliza os PDFs.
Pedidos repetidos preservam as folhas e os QR codes existentes. Num novo pedido
de impressão, novos alunos acrescentam cinco páginas cada um ao PDF; pedidos antigos não
removem alunos já incluídos. O endpoint XML-RPC permite gerar e voltar a imprimir
as folhas mesmo depois da data do exame.

| Endpoint | Métodos | Funcionalidade |
| --- | --- | --- |
| `/` ou `/exams` | GET | Listagem de exames impressos e ligação aos PDFs. |
| `/RPC2` | POST XML-RPC | Receber pedidos de impressão. |
| `/exams/<exam_id>/pdf` | GET | Visualizar o PDF do exame no navegador. |
| `/exams/<exam_id>/pdf/save` | POST | Guardar o PDF atual em `printing_service/output`. |
| `/exams/pdf/saved` | GET | Confirmar a gravação do PDF e apresentar a listagem. |

O PDF usa `printing_service\Exam-template.pdf`. O serviço usa
Flask-XML-RPC-Reloaded, um fork compatível com Python 3 da extensão
Flask-XML-RPC referida nas aulas. Modelos em
`printing_service/printing_data.py`: `PrintedExam` e `ResolutionSheet`.

### Correction Service

O Correction valida as digitalizações por caderno, separa as respostas por
questão e oculta os QR nas imagens de correção. Cada professor só pode
consultar e corrigir as respostas que lhe foram atribuídas.

| Endpoint | Métodos | Funcionalidade |
| --- | --- | --- |
| `/` | GET | Resumo de digitalizações, respostas pendentes, progresso e atalhos de correção. |
| `/assignments` | GET, POST | AD_4: atribuir manualmente uma questão ou distribuir respostas pelos professores. |
| `/results/publication` | GET, POST | Consultar entregas, registar ocorrências e agendar a publicação. |
| `/reviews` | GET, POST | Consultar pedidos e atribuir cada caderno a um professor relator. |
| `/grades/retry` | POST | Reenviar as notas pendentes ao Grades. |
| `/assignments/success` | GET | Confirmar a atribuição de professor. |
| `/scans/upload` | GET, POST | AD_5: carregar e processar uma digitalização. |
| `/answers` | GET | PR_1: listar respostas por corrigir. |
| `/answers/<id>/correct` | GET, POST | PR_2: consultar e guardar uma correção. |
| `/answers/corrected` | GET | PR_3: listar respostas corrigidas. |
| `/review-answers` | GET | Listar questões de revisão atribuídas ao professor. |
| `/review-answers/<id>/correct` | GET, POST | Guardar a segunda correção, sem mostrar a primeira nota/comentário. |
| `/answers/<id>/correct/success` | GET | Confirmar a gravação de uma correção. |
| `/scans` | GET | Consultar digitalizações, validações e respostas como administrador. |
| `/scans/<id>/confirm-review` | POST | Confirmar a análise das páginas não identificadas de uma digitalização. |
| `/scans/success` | GET | Confirmar o upload e apresentar as digitalizações. |
| `/answers/<id>/page.pdf` | GET | Consultar a página processada em PDF. |
| `/answers/<id>/page.png` | GET | Consultar a imagem processada. |
| `/scans/<id>/original.pdf` | GET | Descarregar o PDF original. |
| `/scans/<id>/validation.csv` | GET | Descarregar o relatório completo da validação. |

Modelos SQLAlchemy em `correction_service/correction_data.py`:
`ProfessorAssignment`, `ExamCorrectionPdf`, `ScannedSheet`, `QuestionCorrection`,
`ExamPublication`, `SheetIncident`, `ReviewRequest` e `QuestionReview`.

Depois do fecho das presenças, o administrador consulta os cadernos efetivamente
entregues. Um caderno entregue mas ainda sem digitalização impede agendar a
publicação até ser registada uma ocorrência. Se for recuperado depois da
publicação dos restantes resultados, pode ser digitalizado e corrigido; o seu
resultado fica disponível após a sincronização das quatro questões.

### Grades Service

Depois de guardar a correção localmente, o Correction envia a nota e a revisão
ao Grades por `PUT /internal/exams/<exam_id>/sheets/<sheet_id>/questions/<question_number>/grade`.
O Grades mantém a revisão mais recente de cada questão e calcula o total do
caderno apenas quando já recebeu as quatro perguntas, contando zero como nota.
Se o envio falhar,
a nota fica pendente e o administrador pode repetir o envio no painel do
Correction. Consultar o [guia do Grades](grades_service/README.md) para os
detalhes da credencial `GRADES_CORRECTION_SECRET` e dos erros da API.
Os resultados ficam ocultos até à publicação efetiva, que é adiada para todo
o exame enquanto houver notas por sincronizar. O aluno pode pedir uma revisão
durante sete dias a contar da publicação efetiva; um segundo professor corrige cada questão
sem ver a nota original. Depois das quatro novas notas sincronizarem, o Grades
atualiza o total e identifica o resultado como «Nota de revisão».

### Log Service

Implementa F01 e os emissores de F03: recebe eventos autenticados em
`POST /internal/events`, grava os cinco campos do §2.7 em SQLite e acrescenta
uma linha JSONL a `log_service\events.log`. O `event_id` identifica o registo
em ambos os destinos. F03 regista as consultas do Exam Presence ao Proxy e ao
Admin e as chamadas XML-RPC do Admin ao Printing. F02 regista os pedidos
recebidos pelo Proxy e as chamadas HTTP aos serviços de aplicação; o POST de
envio ao próprio Log não é registado, evitando recursão. Os eventos omitem
query strings, corpos, palavras-passe e cookies. Define `LOG_SERVICE_URL` e o
mesmo `LOG_SERVICE_SECRET` no Log, no Exam Presence, no Admin e no Proxy. Se o
Log estiver indisponível, os emissores avisam no log local e continuam a operação.
Detalhes em [log_service/README.md](log_service/README.md).

## Testes

Os testes usam bases de dados e diretórios temporários.
As instâncias criadas ao importar os módulos de teste usam bases em memória,
sem criar ou alterar os ficheiros SQLite normais dos serviços.

```powershell
.\venv\Scripts\python.exe -m unittest discover -s user_service -p "test*.py" -v
.\venv\Scripts\python.exe -m unittest discover -s admin_service -p "test*.py" -v
.\venv\Scripts\python.exe -m unittest discover -s printing_service -p "test*.py" -v
.\venv\Scripts\python.exe -m unittest discover -s correction_service -p "test*.py" -v
.\venv\Scripts\python.exe -m unittest discover -s grades_service -p "test*.py" -v
.\venv\Scripts\python.exe -m unittest discover -s proxy_service -p "test*.py" -v
.\venv\Scripts\python.exe -m unittest discover -s exam_presence_service -p "test*.py" -v
.\venv\Scripts\python.exe -m unittest discover -s log_service -p "test*.py" -v
```

## Limpar bases de dados, caches e PDFs gerados

Quando o modelo de dados mudar durante o desenvolvimento, recriar as bases de dados
e importar novamente as contas e as inscrições de teste. Os serviços criam as
tabelas a partir dos modelos SQLAlchemy no arranque.

Parar os serviços que serão limpos e executar, na raiz do projeto:

| Limpeza | Comando |
| --- | --- |
| Bases de dados, logs, caches e PDFs gerados | `python clean.py` |
| Apenas bases de dados dos serviços | `python clean.py --databases-only` |
| Bases de dados, caches e output de um serviço | `python clean.py --service NOME_DO_SERVICO` |
| Apenas a base de dados de um serviço | `python clean.py --databases-only --service NOME_DO_SERVICO` |
| Apenas a pasta `printing_service/output` | `python clean.py --output-only` |

Substituir `NOME_DO_SERVICO` pelo nome do serviço a limpar. Os valores aceites
são `user_service`, `admin_service`, `printing_service`, `correction_service`,
`exam_presence_service`, `grades_service`, `proxy_service` e `log_service`.
A opção `--service` pode ser repetida para selecionar vários serviços.
Acrescentar `--dry-run` a qualquer comando para simular sem apagar ficheiros.

A limpeza de bases de dados apaga os dados e os ficheiros auxiliares SQLite.
O log de eventos F01 também é removido na limpeza normal do Log Service.
As caches são as pastas `__pycache__`; o output aplica-se apenas ao Printing
Service. `--output-only` preserva os PDFs guardados na base de dados e não pode
ser combinado com `--databases-only` ou com outro serviço.

O código, o ambiente virtual e o `Exam-template.pdf` são preservados.
As bases de dados, caches e output são recriados quando necessários.
Diretórios personalizados com `PRINTING_OUTPUT_DIR` não são limpos.

## Estado da Parte 2

A sincronização das notas, o cálculo da classificação por caderno, a página
de resultados e o PDF do aluno estão implementados. O percurso integrado desde
a impressão e o registo da entrega até à publicação e revisão foi testado com
dados de teste e páginas rasterizadas; não foi usado um scanner físico. E01
(contagens por exame), E02 (dashboard por exame) e F02 (registo de entradas e
saídas do Proxy) estão implementados. O acesso móvel ao portal e o registo de
presença pelo Proxy também foram validados.

**Por concluir ou melhorar:** proteger diretamente as páginas dos serviços que
ainda dependem do Proxy ou de proteção externa; completar F03, incluindo as
chamadas diretas do Correction ao Admin e ao Grades e a identificação do
utilizador nos eventos; decidir se o Log deve guardar eventos semânticos de
alteração de notas; executar os cenários T01 e T02; e concluir o inventário
técnico X01. A tabela de correções dos professores também continua a precisar
de revisão visual. O teste com scanner físico não foi feito. A validação móvel
usou o Proxy como única entrada de rede; não testámos serviços em computadores
separados. Os estados detalhados estão no
[plano de tarefas](refs/ADInt_Grupo10_Plano_de_Tarefas_Parte2.xlsx) e as regras
validadas em [Validações implementadas](docs/validacoes_implementadas.md).
