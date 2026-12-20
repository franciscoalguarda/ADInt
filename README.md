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

Na mesma cópia local do projeto, as credenciais internas são geradas e
reutilizadas automaticamente pelos serviços, incluindo o Log e o Exam Presence.
Os serviços podem ser iniciados em qualquer ordem. Para instalações distribuídas,
consultar os [contratos entre serviços](docs/contratos_servicos_parte2.md).

Executar cada comando numa janela diferente a partir da raiz do projeto.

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
servidores diferentes. O Proxy escuta por omissão em `0.0.0.0`, permitindo
ligações pelo endereço local e pelo endereço IP do computador na rede. Os
serviços internos escutam por omissão em `127.0.0.1`.

Para testar um telemóvel ou outro computador na mesma rede, inicia os serviços
no computador servidor normalmente. Na janela do Proxy:

```powershell
.\venv\Scripts\python.exe proxy_service\proxy_app.py
```

Usa `ipconfig` para obter o IPv4 do servidor e permite no firewall apenas o
acesso dos dispositivos de teste à porta TCP `5000`. Não abras as portas dos
outros serviços (`5001`–`5007`) aos utilizadores regulares; mantêm-se em
`127.0.0.1`. A exceção prevista para o superutilizador é o User Service: se for
necessário aceder-lhe remotamente, restringe a porta `5001` ao dispositivo
desse utilizador. Se os serviços forem distribuídos por vários computadores,
usa uma rede privada e regras de firewall que permitam apenas as chamadas entre
serviços necessárias. Para configurar o endereço de escuta de cada serviço,
define a variável correspondente antes de o iniciar:

| Serviço | Variável | Endereço por omissão |
| --- | --- | --- |
| Proxy | `PROXY_HOST` | `0.0.0.0` |
| User | `USER_HOST` | `127.0.0.1` |
| Admin | `ADMIN_HOST` | `127.0.0.1` |
| Printing | `PRINTING_HOST` | `127.0.0.1` |
| Correction | `CORRECTION_HOST` | `127.0.0.1` |
| Exam Presence | `EXAM_PRESENCE_HOST` | `127.0.0.1` |
| Grades | `GRADES_HOST` | `127.0.0.1` |
| Log | `LOG_HOST` | `127.0.0.1` |

Numa instalação distribuída, usa o IP privado do computador do serviço e
configura os URLs dos serviços chamadores e as credenciais partilhadas,
conforme os [contratos](docs/contratos_servicos_parte2.md).

Se escolheres ligar o Proxy exclusivamente ao IP da LAN através de `PROXY_HOST`,
configura também `ADMIN_PROXY_URL`, `EXAM_PRESENCE_PROXY_URL` e
`CORRECTION_PROXY_URL` com esse endereço nos respetivos serviços e partilha os
segredos `ADMIN_PROXY_SECRET`, `EXAM_PRESENCE_PROXY_SECRET` e
`CORRECTION_PROXY_SECRET` com o Proxy. Com a configuração predefinida, os
serviços no mesmo PC continuam a usar os seus URLs locais.

Usa apenas uma rede de teste confiável e isolada: esta configuração usa HTTP,
pelo que credenciais e cookies de sessão não são cifrados em trânsito. Não
exponhas o servidor de desenvolvimento à Internet; uma instalação real precisa
de HTTPS e de um servidor WSGI de produção.

No telemóvel, abre `http://192.168.1.20:5000/login`, entra como Vigilante e
acede a **Registar presença**. O botão **Fotografar QR** pede ao navegador a
câmara traseira do telemóvel e **Escolher imagem** permite selecionar uma
imagem da galeria. O formulário envia os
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
O menu do administrador agrupa as operações por serviço. **Alunos Inscritos** consulta as inscrições
existentes. Para inscrever alunos ou pedir a impressão, escolhe primeiro o exame
em **Exames agendados**; os atalhos **Inscrever alunos** e **Pedir a impressão
de cadernos** abrem a mesma lista. O menu também dá acesso às estatísticas e ao
progresso da correção.

## Funcionalidades, páginas e endpoints

### Proxy e Exam Presence

O Proxy autentica o utilizador em `/login` através do User, guarda a sessão e
verifica a função ativa em cada pedido. As tabelas seguintes usam os caminhos
internos dos serviços. No portal, as páginas de gestão usam os prefixos
`/admin` e `/correction`. O aluno consulta as suas inscrições em
`/my-exams` e os resultados e resoluções em `/grades/results`.

O vigilante abre `/exam-presence/`, escolhe o exame, indica o número civil do
aluno e fotografa o QR da capa ou seleciona uma imagem existente. O navegador
usa a biblioteca jsQR, inicialmente com uma imagem limitada a 1600 píxeis no
lado maior. Se a leitura falhar, tenta automaticamente outras resoluções,
contraste em tons de cinzento, suavização e regiões sobrepostas da fotografia.
O pedido `POST /exam-presence/api/presences` valida a
inscrição e o caderno. Uma repetição idêntica recupera o registo existente.

| Serviço | Endpoint | Métodos | Funcionalidade |
| --- | --- | --- | --- |
| Proxy | `/` | GET | Menu do papel ativo ou redirecionamento para a página do aluno/vigilante. |
| Proxy | `/login` | GET, POST | Autenticação pelo ID de utilizador e palavra-passe. |
| Proxy | `/session/role` | POST | Selecionar um papel atribuído à conta. |
| Proxy | `/logout` | POST | Terminar a sessão. |
| Exam Presence | `/` | GET | EI_1: formulário único de registo de presença. |
| Exam Presence | `/api/presences` | POST | EI_1: registar a entrega por AJAX. |

O modelo `ProxySession` (`proxy_service/proxy_data.py`) guarda o hash do token,
o utilizador, os papéis, o papel ativo e a expiração. O modelo
`StudentExamAttendance` (`exam_presence_service/exam_presence_data.py`) guarda
exame, aluno, caderno, número civil e data/hora de registo. O par exame/aluno é
único e cada caderno tem um único titular.

O inventário das rotas públicas encaminhadas e das APIs internas, incluindo os
métodos e credenciais, está nos [contratos dos serviços](docs/contratos_servicos_parte2.md).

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

Modelos SQLAlchemy em `user_service/user_data.py`: `User`, `Role`,
`StudentIdentity`, `Course`, `UserCourse` e a tabela de associação `UserRoles`
(`user_roles`). Esta estrutura normalizada suporta mais do que um papel por
utilizador e associa números civis aos alunos e disciplinas aos alunos e professores.

### Admin Service

Permite agendar e listar exames, inscrever alunos por CSV ou por disciplina,
listar inscrições e pedir a impressão das folhas. A lista CSV de inscrições
deve conter a coluna `student_id` (ou `student_identifier`). O pedido de
impressão chama o Printing Service por XML-RPC.

| Endpoint | Métodos | Funcionalidade |
| --- | --- | --- |
| `/` | GET | Resumo de exames e inscrições, cartões de ação e guia de preparação. |
| `/dashboard` | GET | E02: cinco contagens por exame e indicação de contagens indisponíveis (via Proxy: `/admin/dashboard`). |
| `/exams/schedule` | GET, POST | AD_1: agendar um exame. |
| `/exams` | GET | Listar exames e aceder às ações de inscrição/impressão. |
| `/exams/success` | GET | Confirmar o agendamento de um exame. |
| `/exams/<exam_id>/enroll` | GET, POST | AD_2: inscrever alunos por CSV ou todos os alunos da disciplina. |
| `/enrollments` | GET | Listar inscrições para a administração. |
| `/internal/student-exams` | GET | ST_1: mostrar ao aluno as suas provas através do Proxy. |
| `/enrollments/success` | GET | Confirmar a inscrição de alunos. |
| `/exams/<exam_id>/order-printing` | POST | AD_3: enviar pedido XML-RPC. |
| `/exams/<exam_id>/printed.pdf` | GET | Abrir o PDF de impressão pelo portal do administrador. |
| `/exams/printing/success` | GET | Confirmar o pedido de impressão. |

Os modelos SQLAlchemy `Exam` e `Enrollment` estão em `admin_service/admin_data.py`.
`Exam` guarda `id`, `date`, `end_date`, `close_attendance_date`, `course_id`, `course`, `enrollment_deadline` e as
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
exames sem inscrições. Quando uma fonte falha, as contagens afetadas mostram
«Indisponível» em vez de zero.

### Printing Service

Recebe `print_exam(exam_id, exam_date, course, student_ids)` por XML-RPC e
transporta os identificadores como texto decimal para suportar inteiros de
64 bits, mantendo-os como inteiros na base de dados. O argumento `course`
contém `course_id` e `course_name`. O serviço gera um único PDF com cinco páginas
por aluno. A capa usa `sheet_id:course_id` e as quatro questões usam
`sheet_id:course_id:question_number`. A página web
lista os exames impressos e disponibiliza os PDFs. O administrador também pode
abrir o PDF na lista de exames do portal: o Proxy chama o Admin, que o obtém
do Printing por XML-RPC. A página própria do Printing é de uso local.
Pedidos repetidos preservam as folhas e os QR codes existentes. Num novo pedido
de impressão, novos alunos acrescentam cinco páginas cada um ao PDF; pedidos antigos não
removem alunos já incluídos. O endpoint XML-RPC permite gerar e voltar a imprimir
as folhas mesmo depois da data do exame.

| Endpoint | Métodos | Funcionalidade |
| --- | --- | --- |
| `/` ou `/exams` | GET | Listagem de exames impressos e ligação aos PDFs. |
| `/RPC2` | POST XML-RPC | Receber pedidos de impressão e fornecer o PDF ao Admin. |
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
Nas filas de respostas por corrigir e corrigidas, apresenta a questão, a
disciplina, a nota, o comentário e as ações disponíveis. O nome da disciplina
é obtido do catálogo de exames do Admin.

A atribuição manual permite adicionar um professor ao grupo de uma questão e
equilibrar as respostas pendentes entre os membros elegíveis, contando as
respostas já corrigidas na carga de trabalho. Também permite transferir uma
resposta de um caderno específico. As respostas corrigidas conservam o professor
original e cada professor fica associado a uma única questão do exame.
Uma nova digitalização deixa as respostas por atribuir até o administrador
executar uma atribuição automática ou manual.
O administrador pode repetir a distribuição automática enquanto houver respostas
por corrigir, para incorporar novos professores e equilibrar a carga pendente.

| Endpoint | Métodos | Funcionalidade |
| --- | --- | --- |
| `/` | GET | Resumo de digitalizações, respostas pendentes, progresso e atalhos de correção. |
| `/assignments` | GET, POST | AD_4: distribuição automática, redistribuição por questão e atribuição individual por caderno. |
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
| `/review-answers/<id>/correct/success` | GET | Confirmar a gravação da revisão. |
| `/review-answers/<id>/page.pdf` e `/review-answers/<id>/page.png` | GET | Consultar a página anonimizada atribuída ao relator. |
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
As respostas guardam a data UTC da primeira correção (`corrected_at`) ou
revisão formal (`reviewed_at`) e a nota imediatamente anterior (`previous_grade`)
quando o professor altera uma classificação já guardada.

Depois do fecho das presenças, o administrador consulta os cadernos efetivamente
entregues. Um caderno entregue mas ainda sem digitalização impede agendar a
publicação até ser registada uma ocorrência. Se for recuperado depois da
publicação dos restantes resultados, pode ser digitalizado e corrigido; o seu
resultado fica disponível após a sincronização das quatro questões.

Na importação, o Correction consulta os cadernos com presença registada no
Exam Presence. Cadernos sem titular ficam retidos com ocorrência `unknown`;
cadernos entregues com páginas em falta recebem `incomplete`. Depois de
concluir todos os uploads, o administrador pode identificar automaticamente
os cadernos entregues mas não digitalizados (`lost`). Uma presença registada
entretanto permite revalidar o mesmo PDF. Após o fecho das presenças, a
publicação exige a confirmação da exclusão dos cadernos sem titular.
Mesmo quando existe um único aluno sem presença, o caderno pode estar vazio;
a digitalização, por si só, não identifica o seu titular. Por isso, não é feita
nenhuma associação automática.
Uma página com QR ilegíveis fica em revisão no PDF. Os cadernos completos,
com presença e sem problemas próprios, ficam imediatamente disponíveis para
atribuição e correção. A análise das páginas não identificadas é confirmada
antes de concluir as digitalizações e agendar a publicação.
Um professor pode assinalar um caderno danificado durante a correção. As
respostas pendentes ficam suspensas até o administrador confirmar o dano ou
autorizar a retoma da correção, podendo carregar uma nova digitalização da página.

### Grades Service

Depois de guardar a correção localmente, o Correction envia a nota e a revisão
ao Grades por `PUT /internal/exams/<exam_id>/sheets/<sheet_id>/questions/<question_number>/grade`.
O Grades mantém a revisão mais recente de cada questão e calcula o total do
caderno apenas quando já recebeu as quatro perguntas, contando zero como nota.
Se o envio falhar,
a nota fica pendente e o administrador pode repetir o envio no painel do
Correction. Consultar o [guia do Grades](grades_service/README.md) para os
detalhes da credencial `GRADES_CORRECTION_SECRET` e dos erros da API.
| Endpoint | Métodos | Funcionalidade |
| --- | --- | --- |
| `/` ou `/results` | GET | ST_2: consultar os resultados das provas do aluno autenticado. |
| `/results/<exam_id>/resolution.pdf` | GET | ST_3: obter o PDF com respostas, notas e comentários. |
| `/results/<exam_id>/review` | POST | Pedir a revisão do caderno. |

O modelo `QuestionGrade` (`grades_service/grades_data.py`) guarda cada nota,
revisão e indicador de revisão por exame, caderno e questão.

Os resultados ficam ocultos até à publicação efetiva, que é adiada para todo
o exame enquanto houver notas por sincronizar. O aluno pode pedir uma revisão
durante sete dias a contar da publicação efetiva; um relator elegível revê as
quatro questões do caderno sem ver as notas originais. A elegibilidade exclui
os professores que corrigiram qualquer questão desse caderno. Depois das quatro novas notas sincronizarem, o Grades
atualiza o total e identifica o resultado como «Nota de revisão».

### Log Service

Implementa F01 e os emissores de F03: recebe eventos autenticados em
`POST /internal/events`, grava os cinco campos do §2.7 em SQLite e acrescenta
uma linha JSONL a `log_service\events.log`. O `event_id` identifica o registo
em ambos os destinos. F03 regista as chamadas internas do Exam Presence, Admin,
Correction e Grades, incluindo XML-RPC do Admin ao Printing. F02 regista os
pedidos do navegador ao Proxy e as chamadas HTTP de saída do Proxy. Os pedidos
internos autenticados ao Proxy são registados pelo serviço de origem. O POST de
envio ao próprio Log fica excluído, evitando recursão. Os eventos omitem query
strings, corpos, palavras-passe e cookies; identificadores de recursos conhecidos
são registados separadamente. A credencial do Log é gerada automaticamente na mesma cópia local do projeto.
O identificador do utilizador autenticado acompanha as chamadas necessárias
através de um cabeçalho assinado para auditoria. As chamadas são registadas pelo
cliente comum `log_service/log_client.py`, que deve acompanhar os serviços numa
instalação distribuída. Se o Log estiver indisponível, os emissores avisam no log
local e continuam a operação.
Detalhes em [log_service/README.md](log_service/README.md).
O modelo `LogEvent` (`log_service/log_data.py`) guarda o ID do evento, cliente,
servidor, método, caminho, utilizador e tipo/ID do recurso, quando disponíveis.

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

Os cenários de integração T01 e T02 iniciam os oito serviços em processos separados,
com portas livres e bases temporárias, e percorrem o portal por HTTP. Simulam
a digitalização por rasterização dos cadernos gerados e avançam o relógio dos
serviços durante o ensaio. O T02 também interrompe e reinicia o Grades e o Log
para verificar o comportamento perante falhas. Podem ser repetidos com:

```powershell
.\venv\Scripts\python.exe -m unittest integration_tests.test_t01 integration_tests.test_t02 -v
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
(contagens por exame), E02 (dashboard por exame), F02 (registo de entradas e
saídas do Proxy) e F03 (registo das chamadas internas) estão implementados.
O acesso móvel ao portal e o registo de presença pelo Proxy também foram
validados. T01 passou com dois alunos, cinco professores e cadernos trocados,
incluindo as duas revisões, o dashboard e a conferência dos eventos do Log.
T02 passou com presenças, digitalizações e notas repetidas, QR de outro exame,
caderno incompleto, recuperação da sincronização após interrupção do Grades,
controlos de acesso, revisão e recuperação após interrupção do Log. Ambos os
ensaios usam as bases temporárias e os serviços reais por HTTP. Os resultados
referem-se aos ensaios já realizados, anteriores às últimas alterações das
digitalizações e atribuições.

**Por concluir ou melhorar:** validar a melhoria da leitura de QR com fotografias
reais, incluindo as fotografias de monitor que falharam antes da alteração e
fotografias de cadernos em papel. As tentativas automáticas em diferentes
resoluções, com contraste, suavização e regiões da imagem já estão implementadas. A tabela de
correções do professor foi simplificada e permite deslocamento horizontal.
O inventário técnico X01 está documentado neste README e nos contratos de
serviços. Falta preparar
o relatório breve de IA (X02) e validar o ZIP de entrega (X03). A consola User e o Printing mantêm os acessos
locais existentes, sem autenticação própria nas respetivas páginas. O teste com
scanner físico não foi feito. A validação móvel usou o Proxy como única entrada
de rede; não testámos serviços em computadores separados. Os estados detalhados estão no
[plano de tarefas](refs/ADInt_Grupo10_Plano_de_Tarefas_Parte2.xlsx) e as regras
validadas em [Validações implementadas](docs/validacoes_implementadas.md).
