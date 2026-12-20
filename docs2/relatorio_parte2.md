<!-- page: Enquadramento e arquitetura -->

<!-- meta -->
MEEC · Aplicações Distribuídas sobre a Internet · Ano letivo 2026/2027

# Sistema de gestão e correção de exames nacionais

**Relatório da parte 2 do projeto**

**Grupo 10**

Francisco António Lisboa Guarda (117392)<br>André Filipe Teigas Vaz (120181)

## 1. Enquadramento e arquitetura

O sistema permite gerir o ciclo de um exame, desde a inscrição e a impressão dos cadernos até ao registo das presenças, digitalização, correção, publicação de resultados e revisão. A solução é composta por oito aplicações Flask independentes, com persistência SQLite através de SQLAlchemy.

O Proxy é o ponto de acesso para administradores, professores, vigilantes e alunos. Autentica o utilizador, verifica o papel ativo e encaminha os pedidos. O superutilizador gere as contas diretamente no User Service. A comunicação entre serviços utiliza HTTP/REST com JSON, com a ligação Admin–Printing realizada por XML-RPC.

## Funcionalidades implementadas

<!-- table-width: 31 -->
| Enunciado | Funcionalidades |
| --- | --- |
| SU_1–SU_3 | Listar, criar e importar utilizadores por CSV. |
| AD_1–AD_3 | Agendar exames, inscrever alunos e pedir impressão. |
| AD_4–AD_6 | Atribuir professores, processar digitalizações e consultar estatísticas. |
| EI_1 | Registar presença pelo telemóvel, com leitura do QR e AJAX. |
| PR_1–PR_3 | Listar respostas atribuídas, corrigir e consultar respostas corrigidas. |
| ST_1–ST_3 | Consultar provas, resultados e PDF da resolução corrigida. |
| Revisão e Log | Publicar resultados, pedir revisão, atribuir relator e registar acessos. |

## Identificadores e anonimato

Cada conta, disciplina, exame e caderno tem um identificador persistente gerado pelo serviço responsável. Os identificadores de 64 bits são transportados como texto decimal quando necessário para preservar a precisão nas APIs. O caderno é associado ao aluno através do registo efetivo de presença. A correção utiliza a referência exame/caderno/questão e as páginas entregues ao professor têm os QR ocultados.


Nas tabelas seguintes, os caminhos são relativos ao serviço indicado. Os parâmetros {e}, {s}, {u}, {q}, {a}, {r} e {p} representam os identificadores de exame, caderno, utilizador, questão, resposta, revisão e PDF, respetivamente.

<!-- page: Proxy -->

# 2. Proxy

<!-- meta -->
Porta 5000

Autentica pelo identificador e palavra-passe através do User. A sessão guarda os papéis atribuídos e o papel ativo, tem validade limitada e pode ser terminada. O portal apresenta um menu por papel. O encaminhamento usa autorizações internas e preserva formulários, AJAX, ficheiros e redirecionamentos.

<!-- table-width: 61 -->
| Método e caminho | Operação |
| --- | --- |
| `GET / · GET/POST /login` | Menu ou autenticação. |
| `POST /session/role · POST /logout` | Alterar papel ativo ou terminar sessão. |
| `GET /my-exams` | Provas em que o aluno da sessão está inscrito. |
| `/admin/* · /correction/*<br>/exam-presence/* · /grades/*` | Encaminhamento das operações autorizadas indicadas nas secções seguintes. |
| `GET /internal/user/courses<br>GET /internal/user/professors<br>GET /internal/user/students` | Consultas de disciplinas e utilizadores elegíveis. |
| `POST /internal/user/students/resolve<br>POST /internal/user/eligibility` | Resolver número civil e validar inscrições. |

## Modelos SQLAlchemy

<!-- table-width: 38 -->
| Modelo SQLAlchemy | Atributos |
| --- | --- |
| `ProxySession` | `token_hash, user_id, roles, active_role, expires_at` |

**ProxySession** guarda a sessão autenticada, incluindo o hash do token, o utilizador, os papéis disponíveis e o papel ativo. A data de expiração limita a validade da sessão.

<!-- page: User Service -->

# 3. User Service

<!-- meta -->
Porta 5001

Gere contas com os papéis Administrador, Professor, Vigilante e Aluno, bem como disciplinas. As palavras-passe são armazenadas como hashes. Professores e alunos têm disciplinas associadas. Cada aluno tem um número de Cartão de Cidadão único de oito algarismos. Um professor pode acumular o papel de vigilante. A importação CSV verifica as mesmas regras do formulário.

<!-- table-width: 61 -->
| Método e caminho | Operação |
| --- | --- |
| `GET / · /list_users · /list_users/sucess` | Consola e listagem de contas. |
| `GET/POST /users/add<br>GET/POST /users/bulk-add` | Criar conta e importar CSV. |
| `POST /internal/authenticate` | Validar credenciais e devolver ID e papéis. |
| `GET /internal/courses · /internal/professors<br>GET /internal/students` | Catálogo e utilizadores por disciplina. |
| `POST /internal/users/eligibility<br>POST /internal/students/resolve` | Elegibilidade por papel e disciplina, resolução de identidade. |

## Modelos SQLAlchemy

<!-- table-width: 38 -->
| Modelo SQLAlchemy | Atributos |
| --- | --- |
| `User` | `id, name, password` |
| `Role` | `id, name` |
| `StudentIdentity` | `student_id, civil_id_number` |
| `Course` | `id, name` |
| `UserCourse` | `user_id, course_id` |
| `UserRoles` | `user_id, role_id` |

**User** guarda as contas e o hash da palavra-passe. **Role** define os papéis disponíveis e **UserRoles** associa cada utilizador aos seus papéis.

**StudentIdentity** associa o número civil à conta do aluno. **Course** guarda o catálogo de disciplinas e **UserCourse** associa professores e alunos às respetivas disciplinas.

<!-- page: Admin Service -->

# 4. Admin Service

<!-- meta -->
Porta 5002 · Prefixo público /admin

Agenda exames com disciplina, datas de início e fim, fecho de presenças, prazo de inscrição e cotação de cada uma das quatro questões. Inscreve alunos por CSV ou por disciplina após verificar a elegibilidade no User através do Proxy. Solicita a impressão e permite abrir o PDF emitido. A página de estatísticas combina cinco indicadores por exame, obtidos dos serviços responsáveis.

## Páginas e endpoints

<!-- table-width: 61 -->
| Método e caminho | Operação |
| --- | --- |
| `GET / · /exams · /enrollments` | Resumo, exames e inscrições. |
| `GET /dashboard` | Estatísticas (AD_6). |
| `GET/POST /exams/schedule` | Agendar exame (AD_1). |
| `GET/POST /exams/{e}/enroll` | Inscrever alunos (AD_2). |
| `POST /exams/{e}/order-printing` | Pedir impressão por XML-RPC (AD_3). |
| `GET /exams/{e}/printed.pdf` | Consultar PDF emitido. |
| `GET /exams/success<br>GET /enrollments/success<br>GET /exams/printing/success` | Páginas de confirmação. |
| `GET /internal/exams · /internal/exams/{e}` | Lista e detalhe de exames. |
| `GET /internal/student-exams<br>GET /internal/students/{u}/enrollments` | Consultar provas do aluno. |
| `GET /internal/exams/{e}/enrollments/{u}<br>GET /internal/exams/{e}/sheets/{s}` | Validar inscrição e pertença do caderno. |

## Modelos SQLAlchemy

<!-- table-width: 38 -->
| Modelo SQLAlchemy | Atributos |
| --- | --- |
| `Exam` | `id, date, end_date, close_attendance_date, course_id, course, enrollment_deadline, question_1_max_grade, question_2_max_grade, question_3_max_grade, question_4_max_grade` |
| `Enrollment` | `exam_id, student_id` |

**Exam** guarda os dados do exame, incluindo os prazos e as cotações das quatro questões. **Enrollment** regista os alunos inscritos, garantindo uma única inscrição por aluno e exame.

## Dashboard

O Admin agrega o número de inscritos localmente e consulta os serviços Exam Presence, Correction e Grades para apresentar as presenças, PDFs completos, PDFs por rever e cadernos corrigidos. As consultas agregadas permitem obter as contagens de todos os exames em três pedidos internos. Uma contagem indisponível é assinalada como tal.

<!-- page: Printing Service -->

# 5. Printing Service

<!-- meta -->
Porta 5003

Gera um PDF com uma capa e quatro páginas de resposta por caderno. As quatro cópias do QR em cada página codificam "sheet_id:course_id" na capa e "sheet_id:course_id:question_number" nas respostas. A repetição da encomenda conserva os identificadores existentes e acrescenta os novos cadernos necessários.

<!-- table-width: 61 -->
| Método e caminho | Operação |
| --- | --- |
| `POST /RPC2 (XML-RPC), também /` | print_exam, get_sheet_exam e get_exam_pdf, chamados pelo Admin. |
| `GET / · /exams · /exams/{e}/pdf` | Consulta local dos exames impressos e do PDF. |
| `POST /exams/{e}/pdf/save<br>GET /exams/pdf/saved` | Guardar o PDF localmente. |

## Modelos SQLAlchemy

<!-- table-width: 38 -->
| Modelo SQLAlchemy | Atributos |
| --- | --- |
| `PrintedExam` | `id, exam_date, course_id, course, pdf_file` |
| `ResolutionSheet` | `id, exam_id, student_id` |

**PrintedExam** guarda os dados da encomenda e o PDF gerado. **ResolutionSheet** identifica cada caderno emitido e o aluno previsto na encomenda, permitindo consultar e reutilizar os identificadores em pedidos de impressão posteriores.

<!-- page: Exam Presence Service -->

# 6. Exam Presence Service

<!-- meta -->
Porta 5005

O vigilante seleciona a prova e introduz o número de Cartão de Cidadão. Pode fotografar o QR da capa ou escolher uma imagem. A biblioteca jsQR lê a fotografia no navegador e tenta outras resoluções, filtros e regiões quando a primeira leitura falha. O formulário envia os dados por AJAX, sem recarregar a página.

Num ensaio móvel, uma fotografia de monitor foi lida a partir da galeria. A captura direta a 64 MP falhou por falta de memória e funcionou numa tentativa a 16 MP. Melhorar o suporte a fotografias de elevada resolução é uma possível evolução futura do projeto.

O serviço resolve a identidade através do Proxy, confirma a inscrição e a pertença do caderno com o Admin e verifica o prazo de presenças. Cada aluno tem um único caderno por exame e cada caderno tem um único titular. Uma submissão idêntica recupera o registo existente.

<!-- table-width: 61 -->
| Método e caminho | Operação |
| --- | --- |
| `GET / · POST /api/presences` | Formulário e gravação da presença (EI_1). |
| `GET /internal/exams/{e}/delivered-sheets` | Cadernos efetivamente entregues. |
| `GET /internal/exams/presence-stats<br>GET /internal/exams/{e}/presence-stats` | Contagem agregada ou individual de presenças. |
| `GET /internal/exams/{e}/students/{u}/presence` | Consultar caderno associado ao aluno. |

## Modelos SQLAlchemy

<!-- table-width: 38 -->
| Modelo SQLAlchemy | Atributos |
| --- | --- |
| `StudentExamAttendance` | `exam_id, student_id, sheet_id, civil_id_number, registered_at` |

**StudentExamAttendance** regista a presença efetiva, a associação entre o aluno e o caderno entregue, o número civil e a data e hora do registo em UTC.

<!-- page: Correction Service -->

# 7. Correction Service

<!-- meta -->
Porta 5004

## Digitalização, distribuição e publicação

O administrador carrega o PDF digitalizado. O serviço lê os QR por página, agrupa as quatro respostas de cada caderno, confirma a pertença ao exame e confronta os cadernos com as presenças registadas. Guarda o PDF original e o resultado da validação. Os reenvios são detetados, preservando as respostas e notas existentes.

As páginas sem identificação inequívoca ficam em revisão. Cadernos completos, com presença e sem problemas próprios, ficam disponíveis para correção. Os QR são ocultados nas quatro zonas previstas no modelo e nas áreas detetadas. São registadas ocorrências "unknown" para cadernos sem presença, "incomplete" para questões inequivocamente em falta e "lost" para entregas sem digitalização após a conclusão dos uploads. Os cadernos sem presença aguardam revalidação ou confirmação da exclusão pelo administrador. O professor ou administrador pode assinalar um caderno "damaged", suspendendo a correção pendente até análise administrativa.

A distribuição automática, acionada pelo administrador, equilibra a carga das respostas pendentes e pode ser repetida com novos professores. Cada professor corrige uma única questão por exame, partilhável com colegas. A atribuição manual pode redistribuir uma questão ou transferir a resposta de um caderno específico. As respostas avaliadas conservam o professor e a nota. A publicação exige o fecho das presenças, correções sincronizadas ou ocorrências válidas e a análise dos problemas de identificação. Um caderno recuperado poderá ser corrigido e ter o seu resultado disponibilizado individualmente.

<!-- table-width: 61 -->
| Método e caminho | Operação |
| --- | --- |
| `GET / · POST /grades/retry` | Resumo e reenvio de notas pendentes. |
| `GET/POST /assignments<br>GET /assignments/success` | Distribuição automática e atribuição manual (AD_4). |
| `GET/POST /scans/upload<br>GET /scans · /scans/success` | Importar e listar digitalizações (AD_5). |
| `POST /scans/{p}/confirm-review` | Confirmar análise das páginas não identificadas. |
| `GET /scans/{p}/original.pdf<br>GET /scans/{p}/validation.csv` | Obter original e relatório de problemas. |
| `GET/POST /results/publication` | Ocorrências, conclusão da digitalização e publicação. |
| `GET/POST /reviews` | Gerir os pedidos e atribuir relatores. |
| `GET /internal/exams/scan-stats<br>GET /internal/exams/{e}/scan-stats` | Estatísticas de digitalização. |
| `GET /internal/exams/{e}/release-state` | Consultar estado da publicação. |
| `POST /internal/exams/{e}/sheets/{s}/review-request` | Receber pedido de revisão do Grades. |
| `GET /internal/exams/{e}/sheets/{s}/correction.pdf` | Fornecer PDF da resolução corrigida ao Grades. |

<!-- page-break -->

## Correção e revisão

O professor consulta exclusivamente as respostas que lhe foram atribuídas. Introduz uma classificação entre 0 e 100% e um comentário. O servidor converte a percentagem em pontos com a cotação da pergunta, valida o comentário e guarda a classificação. A nota e a respetiva versão são sincronizadas com o Grades. Uma falha de envio mantém a nota local disponível para reenvio.

O administrador atribui cada revisão a um relator da disciplina que não participou na correção inicial do caderno. O relator avalia as quatro questões sem ver as notas ou comentários originais. A revisão preserva as classificações iniciais e envia as quatro novas notas para disponibilização dos resultados e do PDF revisto.

<!-- table-width: 61 -->
| Método e caminho | Operação |
| --- | --- |
| `GET /answers · /answers/corrected` | Respostas pendentes (PR_1) e corrigidas (PR_3). |
| `GET/POST /answers/{a}/correct<br>GET /answers/{a}/correct/success` | Consultar e guardar correção (PR_2), comunicar danos. |
| `GET /answers/{a}/page.pdf ou page.png` | Página anonimizada da resposta. |
| `GET /review-answers` | Questões de revisão atribuídas. |
| `GET/POST /review-answers/{r}/correct<br>GET /review-answers/{r}/correct/success` | Consultar e guardar avaliação de revisão. |
| `GET /review-answers/{r}/page.pdf ou page.png` | Página anonimizada para o relator. |

<!-- page-break -->

## Modelos SQLAlchemy

<!-- table-width: 38 -->
| Modelo SQLAlchemy | Atributos |
| --- | --- |
| `ProfessorAssignment` | `id, professor_id, exam_id, question_number` |
| `ExamCorrectionPdf` | `id, exam_id, filename, pdf_file, pdf_sha256, needs_review, review_issues, unidentified_pages_confirmed` |
| `ScannedSheet` | `exam_correction_pdf_id, sheet_id, ready, review_issues` |
| `QuestionCorrection` | `id, exam_correction_pdf_id, exam_id, sheet_id, question_number, professor_id, page_pdf_file, page_png_file, evaluated, grade, previous_grade, corrected_at, grade_percentage, grade_revision, synced_grade_revision, comment` |
| `ExamPublication` | `exam_id, release_at, last_synced_at` |
| `SheetIncident` | `exam_id, sheet_id, reason, confirmed, resolved, reported_answer_id, last_synced_at` |
| `ReviewRequest` | `id, exam_id, sheet_id, reviewer_id, status, requested_at, completed_at, review_pdf_file` |
| `QuestionReview` | `id, review_request_id, question_correction_id, grade, previous_grade, reviewed_at, grade_percentage, comment` |

**ProfessorAssignment** associa o professor à única questão que pode corrigir por exame. **ExamCorrectionPdf** guarda cada PDF digitalizado e a sua validação. **ScannedSheet** regista o estado de cada caderno no PDF e os problemas detetados.

**QuestionCorrection** guarda a resposta anonimizada, a atribuição, a avaliação e as versões necessárias à sincronização das notas. **ExamPublication** controla a data de publicação dos resultados. **SheetIncident** regista e acompanha as ocorrências associadas aos cadernos.

**ReviewRequest** acompanha o pedido de revisão, o relator, o estado e o PDF revisto. **QuestionReview** guarda a avaliação de cada questão durante a revisão. As datas da primeira correção e da primeira avaliação de revisão são guardadas em UTC, sendo conservada a nota anterior quando uma classificação já guardada é alterada.

<!-- page: Grades Service -->

# 8. Grades Service

<!-- meta -->
Porta 5006

Recebe notas em pontos do Correction por REST, com número de revisão para manter a versão mais recente. Soma as quatro questões por caderno, contando zero como uma nota válida. Liga o aluno autenticado à sua presença e apresenta os resultados apenas após a publicação. O aluno pode consultar a resolução corrigida em PDF e pedir uma revisão no prazo de sete dias.

<!-- table-width: 61 -->
| Método e caminho | Operação |
| --- | --- |
| `GET / · /results` | Resultados das provas do aluno (ST_2). |
| `GET /results/{e}/resolution.pdf` | Descarregar resolução corrigida (ST_3). |
| `POST /results/{e}/review` | Pedir revisão do caderno. |
| `PUT /internal/exams/{e}/sheets/{s}/questions/{q}/grade` | Guardar nota de uma questão. |
| `PUT /internal/exams/{e}/sheets/{s}/review` | Atualizar as quatro notas revistas em conjunto. |
| `GET /internal/exams/grade-stats<br>GET /internal/exams/{e}/grade-stats` | Contagens de cadernos corrigidos. |
| `GET /internal/exams/{e}/sheets/{s}/result` | Consultar o resultado do caderno. |

## Modelos SQLAlchemy

<!-- table-width: 38 -->
| Modelo SQLAlchemy | Atributos |
| --- | --- |
| `QuestionGrade` | `id, exam_id, sheet_id, question_number, grade, revision, reviewed` |

**QuestionGrade** guarda a classificação mais recente de cada questão do caderno. O número de versão impede que uma sincronização desatualizada substitua uma nota mais recente, e o indicador de revisão identifica as classificações resultantes da revisão formal.

<!-- page: Log Service -->

# 9. Log Service

<!-- meta -->
Porta 5007

Regista pedidos do navegador ao Proxy, os pedidos de saída do Proxy e as comunicações internas entre serviços, incluindo XML-RPC. A identidade do utilizador autenticado acompanha os pedidos necessários, através de um cabeçalho assinado. Cada evento é armazenado em SQLite e numa linha JSON do ficheiro "events.log", com o mesmo identificador.

Se o Log estiver indisponível, os serviços avisam localmente e continuam a operação; os eventos não entregues durante a falha podem perder-se.

Os cinco elementos exigidos são o cliente, o servidor, o endpoint (método e caminho), o identificador do utilizador responsável e o recurso associado. A identidade e o recurso podem estar ausentes quando o pedido não permite determiná-los. Os dados sensíveis do corpo dos pedidos e as credenciais ficam excluídos dos registos.

<!-- table-width: 61 -->
| Método e caminho | Operação |
| --- | --- |
| `POST /internal/events` | Receber e persistir um evento autenticado. |

## Modelos SQLAlchemy

<!-- table-width: 38 -->
| Modelo SQLAlchemy | Atributos |
| --- | --- |
| `LogEvent` | `event_id, client, server, method, path, user_id, resource_type, resource_id` |

**LogEvent** guarda cada evento de comunicação, permitindo identificar a origem, o destino, a operação, o utilizador responsável e o recurso associado ao pedido.

<!-- page: Execução dos componentes -->

# 10. Execução dos componentes

Criar um ambiente virtual Python e instalar as dependências indicadas no ficheiro "requirements.txt" de cada serviço. A partir da raiz do projeto, iniciar cada aplicação numa janela de terminal separada, utilizando o interpretador do ambiente virtual.

<!-- table-width: 34 -->
| Componente e porta | Ficheiro de execução |
| --- | --- |
| Proxy · 5000 | `python proxy_service/proxy_app.py` |
| User · 5001 | `python user_service/us_app.py` |
| Admin · 5002 | `python admin_service/as_app.py` |
| Printing · 5003 | `python printing_service/ps_app.py` |
| Correction · 5004 | `python correction_service/cs_app.py` |
| Exam Presence · 5005 | `python exam_presence_service/ep_app.py` |
| Grades · 5006 | `python grades_service/grades_app.py` |
| Log · 5007 | `python log_service/log_app.py` |

## Acesso ao sistema

O superutilizador acede a `http://127.0.0.1:5001` para criar ou importar contas. Os restantes utilizadores acedem ao portal em `http://127.0.0.1:5000` e iniciam sessão. Para aceder por um dispositivo na mesma rede, utiliza-se o endereço IP do computador servidor e a porta 5000.

O Proxy escuta por omissão em `0.0.0.0` e os serviços internos em `127.0.0.1`. Numa instalação local as credenciais internas são geradas automaticamente. A instalação em computadores distintos permite configurar individualmente endereços de escuta, URLs de destino e credenciais partilhadas através de variáveis de ambiente.

## Fluxo de utilização

O superutilizador cria as contas e associa disciplinas. O administrador agenda uma prova, inscreve alunos e solicita os cadernos. Durante o exame, o vigilante associa os cadernos entregues aos alunos. Após a digitalização, o administrador distribui as respostas. Os professores efetuam a correção, o administrador agenda a publicação e o aluno consulta a nota e o PDF da resolução. Se solicitar revisão, o administrador atribui um relator elegível, que revê as quatro questões.

## Validação e limitações

Passaram 347 testes dos serviços e os dois percursos integrados T01 e T02, executados com bases temporárias. Os testes integrados usam HTTP e páginas rasterizadas; não substituem ensaios com scanner físico nem uma instalação em computadores separados.
