# Parte 2 — Identidades e contratos dos serviços (A01)

O [enunciado da Parte 2](../refs/26-27-projecto-p2.pdf) exige um identificador único por caderno (§1.3) e um registo de presença com o número de identificação civil, o exame, o caderno lido e a data/hora (§2.6.1). O §2.9 deixa ao grupo a escolha dos tipos de identificador. A folha **Tarefas** do [plano do Grupo 10](../refs/ADInt_Grupo10_Plano_de_Tarefas_Parte2.xlsx) identifica a A01 como dependência da autenticação, das presenças, das notas e dos registos.

## Quem atribui e valida cada identificador

| Identificador | Autoridade e âmbito | Estado no repositório ou decisão do grupo |
| --- | --- | --- |
| `user_id` | O SQLite gera `User.id` para cada conta nova. | `student_id` e `professor_id` referenciam o mesmo `User.id`, validado com o papel correspondente. Os IDs já atribuídos mantêm-se. `Role.id` é local ao User. |
| `civil_id_number` | O número provém do documento de identificação civil. O superutilizador fornece-o em `civil_id` e o User guarda a correspondência em `StudentIdentity`. | A associação é obrigatória para novos alunos e única por número civil. O valor é texto com exatamente oito algarismos (0 a 9) para preservar zeros à esquerda. A pesquisa de um aluno pelo número civil está reservada à validação de identidade pelo vigilante (C02). O sistema identifica a conta pelo `student_id`. |
| `course_id` | O User gera `Course.id` no catálogo de disciplinas. Uma associação liga uma conta a uma disciplina pelo par `(user_id, course_id)`. | O Admin valida e guarda o ID ao agendar. O nome da disciplina é guardado para apresentação no Admin e no Printing. |
| `exam_id` | O Admin gera `Exam.id` ao agendar. Os restantes serviços referenciam esse mesmo ID. | Já existe. Uma inscrição é identificada pelo par `(exam_id, student_id)`, gerido pelo Admin. |
| `sheet_id` | O Printing gera `ResolutionSheet.id`, único entre todos os cadernos emitidos. O QR da capa contém `sheet_id:course_id` e o de cada resposta contém `sheet_id:course_id:question_number`. | A reimpressão reutiliza o ID. O Exam Presence verifica a disciplina selecionada com o QR da capa. O Correction lê a disciplina e o número da questão e recusa digitalizações com disciplinas misturadas. |
| `assignment_id`, `scan_id`, `answer_id` | O Correction gera `ProfessorAssignment.id`, `ExamCorrectionPdf.id` e `QuestionCorrection.id`, respetivamente. | São IDs locais do Correction. `ProfessorAssignment` guarda um professor por exame e permite vários professores para a mesma questão. A referência a usar entre serviços para uma questão é `(exam_id, sheet_id, question_number)`, com números de questão de 1 a 4. |
| Presença | O Exam Presence confirma e mantém a associação `(exam_id, student_id, sheet_id)`. | Implementado na C03. `(exam_id, student_id)` identifica uma presença. Cada `sheet_id` pode ter um único titular. |
| Nota por questão | O Grades identifica cada nota pela referência `(exam_id, sheet_id, question_number)`. | Implementado na D10. A chave identifica a nota mesmo quando o seu valor muda. |
| `event_id` | O Log atribui um ID a cada evento persistido. | Implementado em F01. O ID decimal permite reconciliar o evento em SQLite com a linha JSONL. A referência ao recurso do pedido é interpretada no âmbito do serviço e do tipo de recurso. |

O Proxy usa o `user_id` emitido no User e o papel ativo da sessão. A opção por inteiros positivos de 64 bits mantém as chaves e os QR existentes. A representação proposta para esses IDs em JSON é texto decimal, para preservar a precisão em JavaScript. O pedido de impressão XML-RPC já transporta os IDs dessa forma. As chaves estrangeiras SQL ligam tabelas da mesma base de dados. As referências entre serviços são confirmadas no serviço responsável.

## Do número civil ao caderno

1. O User associa à conta com papel `Student` o número verificado no documento. As contas já existentes podem receber essa associação quando o número for confirmado. Uma conta com o papel `Student` tem de ter uma associação válida para ser resolvida pelo número civil na confirmação da presença.
2. No exame, o vigilante seleciona a prova, indica o número civil e lê o QR. O Exam Presence pede ao Proxy que resolva o número através do User. Depois pede ao Admin que confirme a inscrição e que verifique se o caderno pertence ao exame. O Admin consulta o Printing por XML-RPC para obter o exame do caderno.
3. O Exam Presence guarda o número civil, `student_id`, `exam_id`, `sheet_id` e a data/hora da confirmação. O Printing mantém a associação da encomenda. É a entrega confirmada que liga o aluno à resolução para a consulta dos resultados.

Por exemplo, se a conta `1` estiver inscrita no exame `42` e o vigilante lhe entregar o caderno `702`, o registo associa `(42, 1)` a `702`. As correções e as notas referenciam o `702` pelas suas questões. O Grades resolve a entrega a partir da conta autenticada para encontrar o caderno certo.

## Convenções dos contratos

Os §§2, 2.8 e 3 do [enunciado](../refs/26-27-projecto-p2.pdf) exigem consultas Pure REST entre serviços, a mediação do Proxy para os utilizadores comuns e a exceção da encomenda de impressão por XML-RPC. A figura do §1.4 liga o User Service ao Proxy e à consola do superutilizador. Nesta arquitetura, o Proxy é o único serviço que chama a API REST do User. O superutilizador acede diretamente à consola web do User.

Os caminhos `/api/` e `/internal/`, os campos JSON e os estados HTTP abaixo são contratos do Grupo 10; as operações assinaladas como implementadas correspondem ao código disponível. As páginas indicadas como existentes vêm da Parte 1. As etapas A–F do [Excel](../refs/ADInt_Grupo10_Plano_de_Tarefas_Parte2.xlsx) indicam quando implementar as operações.

- Os identificadores nas rotas e no JSON são textos decimais positivos, exceto o `civil_id_number`, que segue o formato do documento e preserva zeros à esquerda. `question_number` é um inteiro entre 1 e 4. Na API REST do Admin, `exam_date` é a data e hora de início em ISO 8601 com o desvio UTC de Lisboa. Na chamada XML-RPC `print_exam`, o argumento `exam_date` segue o formato `YYYY-MM-DD`. `registered_at` é um instante UTC gerado pelo servidor.
- O Proxy obtém o utilizador e o papel ativo da sessão. Encaminha a identidade num contexto interno autenticado, juntamente com o método, os parâmetros e o corpo do pedido. Devolve o estado HTTP e o tipo de conteúdo e encaminha ficheiros e redirecionamentos pelo endereço do portal. Cada serviço verifica o chamador e a autorização sobre o recurso pedido. A proteção do canal interno e da sessão é definida nas tarefas de integração do Proxy.
- Os erros JSON usam `error` como código estável. Usar `400` para um pedido malformado, `401` para credenciais ou sessão inválidas, `403` quando o chamador carece de permissão, `404` para um recurso desconhecido, `409` para um conflito com dados existentes, `422` quando os dados violam uma regra da operação e `503` quando uma dependência obrigatória está indisponível. As páginas podem apresentar o erro correspondente em HTML.

## APIs internas

### Consultas ao User através do Proxy

Na autenticação (A02), o Proxy já envia `user_id` e `password` por REST para `POST /internal/authenticate` no User. O User verifica a palavra-passe contra o hash guardado e devolve `user_id` e `roles`. Credenciais inválidas dão `401`.

Para as consultas propostas, o serviço consumidor pede os dados ao Proxy. O Proxy autentica o serviço chamador, aplica as permissões da tabela e encaminha os campos previstos para a operação REST no User. O User valida os dados e responde ao Proxy, que devolve o resultado em JSON ao serviço chamador.

| Chamador autorizado do Proxy | Operação interna no Proxy | Operação REST no User | Pedido | Resposta |
| --- | --- | --- | --- | --- |
| Admin ao preparar ou validar o agendamento (D01) | `GET /internal/user/courses` | `GET /internal/courses` | Sem corpo. | Lista com `course_id` e `course_name`. |
| Correction para listar e validar professores na atribuição (D05) | `GET /internal/user/professors?course_id={course_id}` | `GET /internal/professors?course_id={course_id}` | Um único `course_id`, em texto decimal positivo de 64 bits. | `200` com `professor_id` em texto e `name` das contas com papel `Professor` associadas à disciplina, por nome e ID. Devolve `[]` quando não há candidatos. Consulta inválida dá `400 invalid_request`. |
| Admin para `Student` (D02) | `POST /internal/user/eligibility` | `POST /internal/users/eligibility` | `user_ids` (lista de textos decimais), `role`, `course_id` (texto decimal) | `200` com uma lista de `user_id` e `status`, pela ordem pedida. Os estados são `eligible`, `unknown_user`, `missing_role` e `missing_course`. |
| Admin para inscrição rápida | `GET /internal/user/students?course_id={course_id}` | `GET /internal/students?course_id={course_id}` | Um único `course_id`, em texto decimal positivo de 64 bits. | `200` com os IDs internos, em texto decimal, dos alunos da disciplina. Devolve `[]` se a lista estiver vazia. |
| Exam Presence ao confirmar uma entrega (C02, consulta disponível) | `POST /internal/user/students/resolve` | `POST /internal/students/resolve` | `civil_id_number` no corpo, como texto com oito algarismos. | `200` com `student_id` em texto decimal. Um pedido inválido dá `400`. Um número sem associação a um aluno dá `404`. |

A consulta da C02 usa dois segredos distintos no cabeçalho `Authorization: Bearer`. Em execução local, as credenciais `EXAM_PRESENCE_PROXY_SECRET` e `USER_PROXY_SECRET` são partilhadas automaticamente. Em máquinas distintas, cada credencial deve ter o mesmo valor no respetivo par de serviços. Um pedido sem a credencial aceite no destino dá `403`. A ausência de configuração ou uma falha no serviço consultado é comunicada ao Exam Presence com `503`. O Exam Presence usa `EXAM_PRESENCE_PROXY_URL` para localizar o Proxy, com o valor predefinido `http://127.0.0.1:5000`.

O Admin e o Proxy partilham a credencial `ADMIN_PROXY_SECRET`. Em execução local a partir da mesma cópia do projeto, o Proxy cria automaticamente a credencial no diretório temporário e o Admin lê-a. Quando os serviços correm em máquinas distintas, recebem o mesmo valor pela variável de ambiente. O Proxy usa `USER_PROXY_SECRET` na chamada ao User. O Admin encontra o Proxy em `ADMIN_PROXY_URL`, com o valor predefinido `http://127.0.0.1:5000`.

Para D13, o Proxy assina a identidade da sessão do aluno para o Grades com
`GRADES_PROXY_SECRET` e o salt `grades.student-results`. O Grades usa
`ADMIN_PROXY_SECRET` para consultar as inscrições e `EXAM_PRESENCE_PROXY_SECRET`
para consultar a entrega. Em execução local, o Proxy cria as credenciais e o
Grades lê-as da mesma cópia do projeto. Numa instalação distribuída, os
serviços indicados têm de receber o mesmo valor de cada segredo.

Para AD_2 e AD_4, a decisão do grupo é exigir a associação prévia à disciplina. O User verifica o papel e a associação `(user_id, course_id)`. No Proxy, a consulta para `Student` usa `ADMIN_PROXY_SECRET` na entrada e `USER_PROXY_SECRET` na chamada ao User. O Proxy normaliza os IDs para texto decimal canónico e verifica se os resultados correspondem à ordem e aos IDs do pedido. Um pedido inválido devolve `400 invalid_request`. Uma credencial recusada ou uma consulta de `Professor` com a credencial do Admin devolve `403 forbidden`. Uma configuração em falta, falha de ligação ou resposta inesperada devolve `503 lookup_unavailable`.

A consulta da lista usa `CORRECTION_PROXY_SECRET` entre Correction e Proxy e `USER_PROXY_SECRET` entre Proxy e User, ambos em `Authorization: Bearer`. Em execução local a partir da mesma cópia do projeto, o Proxy cria estas credenciais no diretório temporário. A lista inclui contas que acumulam os papéis de Professor e Vigilante. Uma credencial recusada dá `403 forbidden`. Uma falha a consultar o User dá `503 lookup_unavailable`.

Ao submeter uma atribuição, o Correction obtém o `course_id` a partir do exame registado no Admin e pede ao Proxy a lista atual de professores dessa disciplina. Exige que o `professor_id` submetido conste da lista antes de abrir a transação de escrita. Uma ausência da lista dá `422` no formulário e uma falha na consulta dá `503`. Em ambos os casos, as atribuições existentes são preservadas.

Na distribuição automática, o formulário envia `exam_id` e `action=distribute`. O Correction consulta os professores elegíveis e guarda um `professor_id` por resposta digitalizada. Cada professor fica afeto a uma única questão no exame, contando as atribuições manuais e automáticas. As respostas pendentes, incluindo as já atribuídas, são equilibradas entre professores existentes e novos membros do grupo. As respostas corrigidas mantêm o professor e a nota. As questões sem professores disponíveis ficam por atribuir. Sem professores elegíveis dá `422`, sem digitalizações dá `409` e uma falha da consulta dá `503`.

A digitalização cria respostas sem professor. A pertença a um grupo em `ProfessorAssignment` só identifica os professores disponíveis para a distribuição dessa questão e desse exame; a atribuição efetiva de uma resposta é sempre gravada explicitamente em `QuestionCorrection.professor_id` por uma operação do administrador.

Na importação do CSV, o Admin envia os IDs distintos e o `course_id` do exame antes de abrir a transação de escrita. Um resultado diferente de `eligible` dá `422` no formulário, com o número de linhas afetadas e um relatório CSV para descarregar. O relatório contém `linha`, `student_id` e `motivo` por ocorrência. Uma falha da consulta dá `503`. Em ambos os casos, as inscrições existentes são preservadas. Se o lote for válido, o Admin volta a verificar o prazo e grava apenas inscrições novas, identificadas por `(exam_id, student_id)`. [Validações implementadas](validacoes_implementadas.md#admin-service--exames-inscrições-e-pedidos-de-impressão)

Na inscrição rápida, o formulário envia `action=enroll_course`. O Admin usa a disciplina do exame escolhido para pedir ao User, através do Proxy, os IDs dos alunos elegíveis. O Proxy exige `ADMIN_PROXY_SECRET` e o User exige `USER_PROXY_SECRET`. O Admin volta a verificar o prazo e grava apenas as inscrições novas, pela mesma transação usada na importação por CSV. Uma falha na consulta dá `503`.

### Admin e Printing

| Destino e operação | Chamador autorizado | Pedido | Resposta |
| --- | --- | --- | --- |
| Admin · `GET /internal/exams` (C02, D01) | Exam Presence para apresentar a lista de provas e Correction para selecionar e validar o exame na atribuição | Sem corpo. | Lista JSON ordenada pela data e hora de início, com desempate por `exam_id`. Cada exame inclui `exam_id`, `exam_date`, `end_date` e `close_attendance_date` em ISO 8601 com o desvio UTC de Lisboa, `course_id` e `course_name`. Devolve `[]` se não houver exames. |
| Admin · `GET /internal/exams/{exam_id}` | Correction em PR_2. | ID decimal positivo de 64 bits na rota, sem zeros iniciais. | `200` com os seis campos da listagem, `max_grade` e `question_max_grades`. Um identificador inválido ou um exame inexistente devolve `404` com `{"error":"exam_not_found"}`. |
| Admin · `GET /internal/exams/{exam_id}/enrollments/{student_id}` (C02) | Exam Presence ao confirmar uma entrega | IDs na rota | `200` com `enrolled` booleano, `exam_date` e `close_attendance_date` com desvio UTC de Lisboa. Devolve `404` com `error: exam_not_found` para um exame inexistente ou ID fora do intervalo. Devolve `400` com `error: invalid_student_id` se o ID do aluno estiver fora do intervalo. |
| Admin · `GET /internal/exams/{exam_id}/sheets/{sheet_id}` (C02/D06) | Exam Presence na entrega e Correction ao importar uma digitalização | IDs na rota. O Admin consulta o Printing por XML-RPC. | `200` com `exam_id`, `sheet_id` e `course_id` em texto decimal. Devolve `400` com `invalid_sheet_id`, `404` com `exam_not_found` ou `sheet_not_found`, `422` com `sheet_exam_mismatch` ou `sheet_course_mismatch`, ou `503` com `printing_unavailable`. |
| Admin · `GET /internal/students/{student_id}/enrollments` (D04, reutilização prevista na D13) | Chamador interno com contexto assinado do aluno autenticado | `student_id` na rota, igual ao ID no contexto assinado | `200` com os exames em que o aluno está inscrito, incluindo provas futuras. Cada exame tem `exam_id`, `exam_date` em ISO 8601 com o desvio UTC de Lisboa, `course_id` e `course_name`. A ordem é pela data e hora, com desempate por `exam_id`. Sem inscrições devolve `[]`. Um ID fora do intervalo devolve `400 invalid_student_id`. Um contexto inválido ou de outro aluno devolve `403`. |
| Printing · `get_sheet_exam(sheet_id)` em `POST /RPC2` ou `POST /` (C02) | Admin, por XML-RPC | `sheet_id` extraído do QR da capa, enviado como texto decimal. | `sheet_id`, `exam_id` e `course_id` como texto decimal. Falha XML-RPC `1` para um ID inválido e `2` para um caderno desconhecido. |
| Printing · `get_exam_pdf(exam_id)` em `POST /RPC2` ou `POST /` | Admin, por XML-RPC | `exam_id` em texto decimal. | PDF guardado como binário XML-RPC; falha `1` para ID inválido e `2` para exame sem impressão. |
| Printing · `POST /RPC2`, também disponível em `POST /` (existente, D03) | Admin, através de `print_exam` em XML-RPC | `exam_id`, `exam_date`, `course` com `course_id` e `course_name`, e `student_ids` como lista de IDs. O Admin envia os IDs como texto decimal. | Mensagem de sucesso que atualmente inclui o caminho do PDF no Printing, ou falha XML-RPC. O caminho é de uso interno. |

As quatro APIs internas de exames do Admin exigem `Authorization: Bearer <segredo>` do serviço autorizado indicado na tabela. O Exam Presence usa `EXAM_PRESENCE_PROXY_SECRET` e o Correction usa `CORRECTION_PROXY_SECRET`. Uma credencial ausente, inválida ou de um serviço sem acesso devolve `403 forbidden`. Se nenhuma das credenciais aceites estiver configurada, devolve `503 service_unavailable`. As consultas das próprias inscrições continuam a usar o token assinado do aluno.

No detalhe do exame, `question_max_grades` é um objeto JSON com as chaves `"1"`, `"2"`, `"3"` e `"4"`. Cada valor é a cotação máxima da pergunta em formato numérico. O Admin calcula `max_grade` pela soma das quatro cotações e devolve-o como número. As listagens de exames e inscrições mantêm os campos anteriores. [Exemplo de resposta](../admin_service/README.md#consultar-as-cotações-por-rest)

O Admin envia ao Printing o ID e o nome da disciplina selecionada no catálogo. O QR da capa permite comparar a disciplina antes de enviar a presença. A consulta ao Admin confirma o exame do caderno, mesmo quando há duas provas da mesma disciplina. O Exam Presence confirma a entrega efetiva, inclusive quando os alunos trocam os cadernos previstos na encomenda.

Na validação da C03, o Exam Presence consulta primeiro a inscrição e só consulta o caderno se o aluno estiver inscrito. A resposta do Admin fornece a disciplina que o Exam Presence compara com o `course_id` lido na capa. `EXAM_PRESENCE_ADMIN_URL` indica o endereço do Admin e usa `http://127.0.0.1:5002` por omissão.

Na D06, o Correction lê os QR e consulta o Admin uma vez por caderno distinto do PDF. Confirma os três identificadores devolvidos e compara a disciplina confirmada com a que leu. Depois consulta `GET /internal/exams/{exam_id}/delivered-sheets` no Exam Presence para comparar todos os cadernos do PDF com as entregas registadas. Um caderno sem presença gera `unknown` e não disponibiliza respostas para correção. A ausência de uma associação a um aluno não prova que o caderno foi resolvido; mesmo com um único inscrito sem presença, o sistema conserva a ocorrência sem atribuir um titular automaticamente. Uma falha da consulta rejeita o upload com `503`. Na D07, uma digitalização com páginas em falta ou repetidas pode ficar registada para revisão depois de confirmada a pertença dos cadernos identificados; cadernos entregues com questões inequivocamente em falta recebem `incomplete`. A presença de uma página não identificada mantém o problema em revisão, mas permite disponibilizar imediatamente cadernos completos e sem problemas próprios. Os cadernos envolvidos em QR contraditórios ficam retidos, assim como os que têm questões sem página identificada. `CORRECTION_ADMIN_URL` indica o endereço do Admin e usa `http://127.0.0.1:5002` por omissão. O Correction também usa `GET /internal/exams` para apresentar o nome da disciplina nas filas do professor.

Na D08, o reenvio de um PDF com o mesmo SHA-256 para o mesmo exame devolve a confirmação da digitalização existente. Se o PDF tinha cadernos retidos por falta de presença e entretanto foi registada uma entrega correspondente, o Correction revalida o mesmo registo e acrescenta apenas as respostas agora válidas. Um PDF diferente fica registado e só acrescenta respostas com uma referência `(exam_id, sheet_id, question_number)` ainda ausente. As restrições de unicidade e a transação de escrita do Correction aplicam-se também a pedidos concorrentes. A resposta originalmente registada conserva a imagem, o corretor, a nota e o comentário.

A gravação na C03 usa as restrições de unicidade do SQLite numa transação. Repetir a associação `(exam_id, student_id, sheet_id)` devolve a presença original e a data de registo inicial. Um aluno com outro caderno na mesma prova dá `409 student_already_has_sheet`. Um caderno já atribuído a outro aluno ou exame dá `409 sheet_already_assigned`.

O Proxy disponibiliza a confirmação em `POST /exam-presence/api/presences`. Requer uma sessão com o papel ativo de Vigilante e devolve erros JSON `401 authentication_required` ou `403 forbidden` consoante a sessão. O Proxy chama `POST /api/presences` no Exam Presence com `EXAM_PRESENCE_PROXY_SECRET` em `Authorization: Bearer`. O endereço vem de `PROXY_EXAM_PRESENCE_SERVICE_URL` e usa `http://127.0.0.1:5005` por omissão.

A página única do vigilante abre em `GET /exam-presence/` no Proxy, que chama `GET /` no Exam Presence. Uma conta só com o papel de Vigilante vai diretamente para esta página após a autenticação. Uma conta Professor/Vigilante escolhe o papel no Proxy e pode voltar à escolha a partir da página. A lista de provas mostra disciplina, data e hora, obtidas do Admin.

O vigilante fotografa o QR da capa na página ou escolhe uma fotografia existente. A imagem é descodificada no navegador com jsQR. A primeira leitura limita o lado maior a 1600 píxeis. Se falhar, são tentadas outras resoluções (1000 e até 2400 píxeis), contraste em tons de cinzento, suavização e regiões sobrepostas da imagem. A leitura termina quando é descodificado um QR e a página valida o formato da capa e compara o `course_id` lido com o da prova selecionada. Se mudar de prova, o QR lido é limpo. O servidor continua responsável por confirmar que o caderno pertence ao exame.

O botão «Registar presença» envia o Cartão de Cidadão, o identificador da prova e o texto do QR ao Proxy num pedido JSON, sem recarregar a página. Tanto um registo novo (`201`) como um registo já existente (`200`) limpam o Cartão de Cidadão e o QR e mantêm a prova selecionada. Se o pedido falhar, a página mostra a mensagem e mantém os dados para correção ou nova tentativa.

### Exam Presence, Correction e Grades

| Destino e operação | Chamador autorizado | Pedido | Resposta |
| --- | --- | --- | --- |
| Exam Presence · `GET /internal/exams/{exam_id}/students/{student_id}/presence` (D13) | Grades com `EXAM_PRESENCE_PROXY_SECRET` | IDs positivos de 64 bits na rota | `200` com `sheet_id` apenas, sem número civil; `404 presence_not_found` sem entrega; `400 invalid_request`, `403 forbidden` ou `503 presence_unavailable` para pedido inválido, credencial recusada ou segredo indisponível. |
| Exam Presence · `GET /internal/exams/{exam_id}/delivered-sheets` | Correction com `EXAM_PRESENCE_PROXY_SECRET` | Exame na rota | `200` com `sheet_ids` (lista de IDs em texto). |
| Exam Presence · `GET /internal/exams/{exam_id}/presence-stats` (E01) | Admin com `EXAM_PRESENCE_PROXY_SECRET` | `exam_id` na rota | `200` com `present_count`, número de alunos com presença confirmada; `400 invalid_request`, `403 forbidden` ou `503 service_unavailable` conforme a validação/autenticação. |
| Grades · `PUT /internal/exams/{exam_id}/sheets/{sheet_id}/questions/{question_number}/grade` (D10 e D11) | Correction com credencial `GRADES_CORRECTION_SECRET` | Referência na rota, `grade` como pontos numéricos já convertidos da percentagem do professor e `revision` positiva como texto decimal | `204` após gravação, repetição idêntica ou receção de uma revisão mais antiga. A mesma revisão com valor diferente dá `409 revision_conflict`. |
| Grades · `GET /internal/exams/{exam_id}/sheets/{sheet_id}/result` (D12) | Chamador interno com credencial `GRADES_CORRECTION_SECRET` | IDs positivos de 64 bits na rota; sem corpo | `200` com `status`, `missing_questions` e `total_grade`. O total só existe quando Q1–Q4 estão guardadas; zero conta como nota. `400 invalid_request` para IDs inválidos, `403 forbidden` para credencial recusada, `503 service_unavailable` sem segredo e `422 grade_total_overflow` se a soma não for finita. |
| Grades · `PUT /internal/exams/{exam_id}/sheets/{sheet_id}/review` | Correction com `GRADES_CORRECTION_SECRET` | `{ "grades": [{ "question_number": 1, "grade": 12.5 }, ...] }`, exatamente Q1–Q4 | Atualiza as quatro notas e incrementa as revisões numa transação. `204` para gravação ou repetição idêntica; `400 invalid_request`, `403 forbidden`, `409 grades_incomplete`, `409 review_conflict` ou `503 service_unavailable`. |
| Correction · `GET /internal/exams/{exam_id}/release-state` | Grades com `GRADES_CORRECTION_SECRET` | `sheet_id` opcional na query string | Estado de publicação, indicador booleano `unavailable`, prazo de revisão e, se enviado o caderno, disponibilidade/estado do pedido. |
| Correction · `POST /internal/exams/{exam_id}/sheets/{sheet_id}/review-request` | Grades com `GRADES_CORRECTION_SECRET` | `Corpo vazio`; o Grades deriva o caderno da presença autenticada | Regista um pedido do aluno. `409 review_not_available` fora do prazo ou sem quatro correções prontas; `409 review_already_requested` para um pedido existente; `400 invalid_request`, `403 forbidden` ou `503` conforme a validação/autenticação. |
| Correction · `GET /internal/exams/{exam_id}/sheets/{sheet_id}/correction.pdf` (D13) | Grades com `GRADES_CORRECTION_SECRET`, após confirmar inscrição, presença e notas completas | `exam_id`, `sheet_id` na rota e `version` na consulta | `200 application/pdf`, quatro páginas com respostas anonimizadas, classificações e comentários finais. O Grades indica `version=original` ou `version=review` conforme as notas publicadas; a versão revista usa o PDF preparado antes do envio do lote. `404` sem caderno completo, `409` se alguma correção não estiver avaliada/sincronizada, `422` se um comentário não couber, `403` com credencial recusada ou `503` sem segredo. |
| Correction · `GET /internal/exams/{exam_id}/scan-stats` (E01) | Admin com token assinado de administrador (`CORRECTION_PROXY_SECRET`) | `exam_id` na rota | `200` com `complete_pdf_count` e `missing_pages_pdf_count`, contagens por PDF distinto. A segunda conta PDFs assinalados para revisão por página em falta ou outro problema da digitalização; `400 invalid_request`, `403 forbidden` ou `503 service_unavailable` conforme a validação/autenticação. |
| Grades · `GET /internal/exams/{exam_id}/grade-stats` (E01) | Admin com `GRADES_CORRECTION_SECRET` | `exam_id` na rota | `200` com `corrected_sheet_count`, número de cadernos com as quatro notas guardadas. Zero é uma nota válida; `400 invalid_request`, `403 forbidden` ou `503 service_unavailable` conforme a validação/autenticação. |

Para o dashboard, as três consultas têm também uma variante agregada sem `exam_id` na rota: `GET /internal/exams/presence-stats`, `GET /internal/exams/scan-stats` e `GET /internal/exams/grade-stats`. Mantêm as mesmas credenciais e devolvem um objeto indexado pelo ID decimal do exame, com as respetivas contagens. Uma resposta válida sem entrada para determinado exame representa zero. Uma fonte indisponível ou resposta inválida é assinalada como indisponível para todas as linhas. O Admin faz três chamadas HTTP por abertura do dashboard, independentemente do número de exames. O Proxy usa um tempo limite de 30 segundos para esta página.

O grupo usa o `student_id` como referência do aluno nas APIs e na chave da presença. A C03 guarda também o número civil na tabela de presenças, conforme o §2.6.1.

O Admin agrega as inscrições locais e estas três respostas através de
`load_exam_statistics(exam_id)`. O resultado contém `exam_id`,
`enrolled_count`, `present_count`, `complete_pdf_count`,
`missing_pages_pdf_count`, `corrected_sheet_count` e `unavailable_sources`.
Uma contagem cuja fonte não respondeu é `null` e a fonte é indicada em
`unavailable_sources`; não é apresentada como zero. Os endpoints são internos
e de leitura, não criam nem alteram registos.

Em PR_2, o Correction verifica primeiro se a resposta pertence ao professor. Ao abrir o formulário, ao confirmar a gravação e em cada submissão, consulta o detalhe do exame no Admin. O número da pergunta guardado na resposta determina a chave em `question_max_grades`. O professor introduz uma percentagem de 0 a 100; o Correction converte-a em pontos multiplicando pela cotação dessa pergunta e dividindo por 100. Se a consulta falhar ou a escala for incoerente, devolve `503`. Uma percentagem inválida devolve o formulário com a mensagem de validação e estado `200`. Em ambos os casos, a submissão fica por gravar e o Correction não envia a nota ao Grades.

O Correction faz a consulta ao Admin antes de reservar a escrita em SQLite e volta a verificar a atribuição dentro da transação. O Proxy admite até 12 segundos para a resposta ao `POST` de correção, que pode envolver chamadas ao Admin e ao Grades.

Na D11, o Correction guarda a percentagem, os pontos convertidos, o comentário e a revisão na mesma transação. A primeira nota tem revisão 1 e uma alteração à percentagem ou aos pontos incrementa a revisão. Alterar apenas o comentário mantém a revisão. Após a gravação local, o Correction envia diretamente ao Grades os pontos convertidos e a revisão pendente. Um `204` confirma a revisão enviada, e uma revisão mais recente pode continuar pendente. Numa execução local, o Grades cria a credencial no diretório temporário e o Correction lê-a.

O administrador pode reenviar as notas pendentes a partir de `POST /correction/grades/retry`. O Proxy encaminha o pedido autenticado para `POST /grades/retry` no Correction. O pedido tem o corpo vazio. O Correction envia as revisões guardadas pelo mesmo contrato com o Grades e devolve `303` para o painel, que apresenta a contagem atualizada.

No fluxo de resultados, só uma consulta autorizada do Grades liga a conta do aluno ao `sheet_id`. Para AD_6, propõe-se que o Admin combine as contagens recebidas com o número de inscritos obtido localmente em `Enrollment`.

O Admin guarda end_date e close_attendance_date, calculadas a partir de durações ou introduzidas diretamente no formulário. A consulta de inscrição inclui exam_date e close_attendance_date; novas presenças só são aceites nesse intervalo. O Correction consulta os cadernos entregues no Exam Presence. Após o prazo de presenças definido no Admin, o administrador
regista ocorrências para os cadernos extraviados, danificados ou incompletos.
A ação `finalize_scans` identifica automaticamente entregas sem digitalização
(`lost`) após a análise das páginas não identificadas. As ações `confirm_unknown`
e `reopen_unknown` confirmam ou reabrem a exclusão de um caderno sem presença
com ocorrência `unknown` antes do agendamento. O agendamento exige que os
cadernos entregues estejam corrigidos e sincronizados ou tenham uma ocorrência
válida e que os cadernos sem presença tenham a exclusão confirmada.

O professor atribuído pode enviar `action=report_damage` em `POST /answers/{answer_id}/correct` para uma resposta pendente. O Correction guarda `damaged` com `reported_answer_id`. O registo direto de `damaged` pelo administrador fica confirmado imediatamente. Ambas as origens suspendem a correção das respostas ainda por avaliar do caderno. O administrador usa `action=confirm_damage` ou `action=dismiss_damage` em `POST /results/publication`, com `exam_id` e `sheet_id`, para confirmar o dano ou autorizar a retoma. Um novo PDF válido substitui as páginas pendentes enquanto o dano estiver aberto. A publicação exige uma decisão sobre as ocorrências comunicadas pelos professores.
A publicação efetiva verifica as revisões pendentes dos cadernos regulares.
O aluno com ocorrência por resolver vê «Resultado indisponível»; o motivo fica
reservado à gestão. Se o caderno for posteriormente recuperado, pode ser
digitalizado e corrigido após a publicação dos restantes, com prazo de revisão
de sete dias a contar da publicação individual.

O pedido ao Correction usa apenas exame e caderno. O administrador atribui uma
revisão completa a um professor relator elegível que não tenha corrigido o
caderno inicialmente. O Correction preserva as avaliações originais, prepara
o PDF revisto e envia as quatro novas notas num lote. O Grades escolhe o PDF
pela marca de revisão da classificação guardada. Uma confirmação perdida pode
ser repetida com a mesma versão do PDF.

### Log

| Operação | Chamador autorizado | Pedido | Resposta |
| --- | --- | --- | --- |
| `POST /internal/events` (F01–F03) | Exam Presence, Admin, Correction e Grades; Proxy na F02 | JSON com exatamente `client`, `server`, `endpoint: {method, path}`, `user_id` (ID decimal ou `null`) e `resource: {type, id}` (ID decimal) ou `null`. Requer `Authorization: Bearer <LOG_SERVICE_SECRET>`. | `201` com `event_id` decimal em texto; o mesmo ID liga a linha SQLite à linha JSONL. `400` para payload inválido, `403` para credencial inválida e `503` sem segredo configurado ou se o ficheiro não puder ser escrito. |

O §2.7 exige os cinco campos, incluindo o identificador do utilizador responsável e o do recurso. F01 persiste-os em SQLite e em `log_service/events.log`, uma linha JSON por evento. F03 regista as chamadas do Exam Presence ao Proxy e ao Admin, do Admin ao Proxy, aos serviços do dashboard e ao Printing por XML-RPC, do Correction ao Admin, Proxy, Exam Presence e Grades, e do Grades ao Admin, Exam Presence e Correction. F02 regista as entradas do navegador/telemóvel no Proxy e as chamadas HTTP de saída do Proxy. Os pedidos internos autenticados ao Proxy são registados pela origem, evitando duplicação do evento.

O identificador do utilizador responsável é obtido a partir da sessão do Proxy ou do token de autenticação recebido pelo Correction e pelo Grades. O cabeçalho `X-Log-Actor`, assinado com `LOG_SERVICE_SECRET` e válido durante dez minutos, acompanha os pedidos que precisam de transmitir o ator entre Proxy, Admin, Exam Presence e Correction. O cabeçalho serve exclusivamente para auditoria e as autorizações existentes continuam a ser exigidas. O Grades regista a identidade do aluno diretamente no Log, sem a enviar ao Correction. O caminho exclui query string e fragmento; os identificadores de recursos conhecidos são registados separadamente. O corpo dos pedidos, números civis, palavras-passe, hashes, cookies e PDFs ficam fora dos eventos. Quando o ator é desconhecido, `user_id` é `null`. Os POSTs ao próprio Log ficam excluídos, evitando recursão. Uma falha de recolha gera um aviso local e suspende novas tentativas de log no mesmo pedido do serviço, que continua a operação.

## Operações disponibilizadas no portal

Os caminhos desta tabela são os caminhos dos serviços de destino. O Proxy usa prefixos públicos por serviço, como `/admin` e `/correction`, para distinguir operações com o mesmo caminho. As operações de sessão pertencem ao próprio Proxy. As operações SU_1–SU_3 são acessíveis diretamente pelo superutilizador no User conforme o §2.8. As páginas de consulta do Printing são de uso local no serviço, e os pedidos do Admin ao Printing usam exclusivamente XML-RPC, conforme o diagrama do §1.4.

O Proxy encaminha as operações públicas previstas nesta tabela. Um pedido do navegador a um caminho interno de um serviço de destino, como `/grades/internal/...`, recebe `404` no Proxy. As consultas internas disponibilizadas pelo próprio Proxy em `/internal/user/` exigem a autenticação do serviço chamador.

| Serviço e operação | Papel autorizado | Dados do pedido e da resposta |
| --- | --- | --- |
| Proxy · `GET/POST /login`, `POST /session/role` e `POST /logout` (A03, B01) | Login para o visitante, seleção de papel e saída para o utilizador autenticado | O login recebe `user_id` e `password`. A escolha recebe apenas o nome de um papel autorizado para a sessão. A saída termina a sessão. |
| User · `GET /list_users`, `GET/POST /users/add`, `GET/POST /users/bulk-add` (SU_1–SU_3) | Superutilizador, diretamente na consola local do User, sem login próprio por decisão do grupo | O formulário e o CSV aceitam `name`, `password`, `role`, `courses` e `civil_id`. Alunos e professores precisam de pelo menos uma disciplina. O CSV de exemplo coloca `civil_id` na última coluna, preenchida para alunos. O SQLite gera o ID interno de cada conta. A listagem apresenta IDs internos, nomes, papéis, disciplinas e o número de Cartão de Cidadão dos alunos. |
| Admin · `GET/POST /exams/schedule`, `GET /exams`, `GET/POST /exams/{exam_id}/enroll` (AD_1, AD_2) | `Administrator` | Agendamento com data, hora, prazo de inscrição e `course_id` validado no catálogo. O upload do CSV valida a elegibilidade antes de gravar. Em caso de falha, o Admin preserva as inscrições existentes. Se houver alunos inelegíveis, o formulário mostra a contagem e disponibiliza o relatório CSV. |
| Admin · `POST /exams/{exam_id}/order-printing` (AD_3) | `Administrator` | A impressão recebe o ID na rota e apresenta o resultado da encomenda. |
| Admin · `GET /exams/{exam_id}/printed.pdf` | `Administrator` através do Proxy | O Admin consulta o Printing por XML-RPC e devolve o PDF em linha. Exame não impresso dá `404`, serviço indisponível `503` e resposta inválida `502`. |
| Admin · `GET /enrollments` | `Administrator` | O Proxy encaminha `/admin/enrollments` para a listagem geral, que apresenta o exame, a data, a disciplina e o `student_id`. |
| Admin · `GET /internal/student-exams` (D04, ST_1) | Proxy com sessão no papel `Student` | O Proxy expõe a página «As minhas provas» em `/my-exams` e encaminha o pedido com o ID do aluno da sessão assinado com `ADMIN_PROXY_SECRET`. O Admin valida a assinatura com um prazo de 60 segundos, apresenta a disciplina e a data das provas e liga à página de resultados em `/grades/results`. |
| Exam Presence · `GET /` e `POST /api/presences` (C03, C04) | `Exam invigilator` | A página EI_1 mostra a lista de exames. O formulário envia `exam_id`, `civil_id_number` e `qr` (o texto da capa) por AJAX. A confirmação devolve `exam_id`, `student_id`, `sheet_id`, `registered_at`. Uma entrega nova dá `201`, uma repetição idêntica dá `200` com a entrega existente e uma atribuição incompatível dá `409`. Um QR de outro exame ou disciplina dá `422` com `sheet_exam_mismatch` ou `sheet_course_mismatch`. |
| Correction · `GET /`, `GET/POST /assignments`, `GET/POST /scans/upload`, `GET /scans` e `GET /scans/{scan_id}/original.pdf` (AD_4, AD_5) | `Administrator` | O Início mostra o resumo da correção e os atalhos de gestão. A atribuição manual recebe `exam_id`, `professor_id` e `question_number`. Com `action=rebalance` acrescenta o professor ao grupo e equilibra as respostas pendentes; com `action=assign_sheet` recebe também `sheet_id` e transfere apenas essa resposta pendente. O professor de uma resposta corrigida permanece inalterado. A distribuição automática recebe `exam_id` e `action=distribute` e redistribui respostas pendentes entre os professores elegíveis. O upload multipart recebe `exam_id` e `file`. A listagem apresenta o resultado do processamento e permite descarregar o PDF original. |
| Correction · `GET /scans/{scan_id}/validation.csv` (AD_5) | `Administrator` | O Proxy encaminha `/correction/scans/{scan_id}/validation.csv` com autorização assinada. Devolve `200` com o anexo CSV em UTF-8 com BOM ou `404` para uma digitalização inexistente. As colunas são `caderno`, `estado`, `pagina_pdf`, `problema` e `instrucao`. Há uma linha por problema e uma por caderno sem problemas próprios. |
| Correction · `GET /answers` (PR_1) | Proxy com sessão no papel `Professor` | O Proxy expõe a página em `/correction/answers` e envia em `Authorization: Bearer` o identificador do professor assinado com `CORRECTION_PROXY_SECRET`. O Correction valida a assinatura com um prazo de 60 segundos e apresenta só as respostas pendentes atribuídas ao professor. |
| Correction · `GET /answers/{answer_id}/page.pdf` ou `.png` (PR_2) | Proxy com sessão no papel `Professor` | O Proxy expõe a página anonimizada em `/correction/answers/{answer_id}/page.pdf` ou `.png` e envia uma assinatura para a consulta de ficheiros. O Correction devolve `404` quando a resposta não existe ou a questão não está atribuída ao professor. |
| Correction · `GET/POST /answers/{answer_id}/correct` e `GET /answers/{answer_id}/correct/success` (PR_2) | Proxy com sessão no papel `Professor` | O Proxy expõe o formulário e a confirmação em `/correction/answers/{answer_id}/correct` e `/correction/answers/{answer_id}/correct/success`. A submissão aceita `grade` como percentagem entre 0 e 100 e `comment`. O Correction verifica a atribuição ao abrir o formulário e na mesma transação que guarda a correção. |
| Correction · `GET /answers/corrected` (PR_3) | Proxy com sessão no papel `Professor` | O Proxy expõe a listagem em `/correction/answers/corrected`. O Correction valida a assinatura e apresenta as respostas já corrigidas das questões atribuídas ao professor, com nota, comentário e ligação para reabrir a correção. |
| Correction · `GET/POST /results/publication`, `GET/POST /reviews` (publicação/revisão) | `Administrator` | Após o prazo de presenças definido no Admin, o administrador regista ocorrências, agenda a publicação e atribui cada revisão a um professor relator. |
| Correction · `GET /review-answers` e `GET/POST /review-answers/{review_id}/correct` | Proxy com sessão no papel `Professor` | O revisor só vê questões que lhe foram atribuídas; a página anonimizada não apresenta a classificação nem o comentário original. |
| Grades · `GET /results`, `POST /results/{exam_id}/review` e `GET /results/{exam_id}/resolution.pdf` (D13, ST_2, ST_3) | `Student` autenticado no Proxy; o Proxy assina o ID da sessão para o Grades | `GET /results` lista todas as inscrições devolvidas pelo Admin, oculta resultados até à publicação, mostra ausência de entrega ou questões por corrigir e apresenta o total apenas com Q1–Q4. O pedido de revisão não recebe `sheet_id` do navegador: confirma inscrição e presença e permite um pedido até sete dias após a publicação. O botão PDF envia apenas `exam_id`; a rota rejeita `student_id` ou `sheet_id` na query string e volta a confirmar inscrição e presença antes de pedir o PDF ao Correction. |

Em AD_1, o grupo acrescentou cotações por exame. O Proxy encaminha o formulário de agendamento para `POST /exams/schedule`. Em **Distribuir igualmente pelas perguntas**, o navegador desativa os quatro campos individuais e envia apenas `max_grade` para a cotação. O Admin divide esse máximo por quatro. O modo personalizado envia também os campos de `question_1_max_grade` a `question_4_max_grade`, uma vez cada. A presença destes campos identifica o modo escolhido. A soma tem de coincidir com o máximo.

Se o pedido omitir todos os campos de cotação, o Admin atribui 5 valores a cada pergunta. Um erro de cotação devolve o formulário com a mensagem de validação, o máximo e as cotações submetidas. O exame fica por criar.

O Correction exige autorização assinada em todas as suas operações web. As páginas de gestão, o PDF original e o relatório de validação exigem a assinatura de Administração. As assinaturas de professor são específicas da operação. O cabeçalho `X-Forwarded-Prefix` serve para gerar os caminhos das páginas do portal.

O número civil introduzido em EI_1 segue do navegador para o Exam Presence pelo Proxy. Para resolver a identidade, o Exam Presence envia-o ao Proxy, que o encaminha para o User. O User devolve apenas o `student_id` na resposta de resolução. A presença conserva o valor exigido no §2.6.1. As respostas ao navegador e as consultas do Grades usam as referências da conta, exame e caderno de que cada operação precisa. O professor acede pelo `answer_id` a uma página com o QR ocultado e recebe apenas os campos da sua correção.

## Verificação documental dos cenários do Excel

Os percursos seguintes verificam os dados e as permissões previstos nos contratos. O [T01](../integration_tests/test_t01.py) e o [T02](../integration_tests/test_t02.py) foram executados com sucesso. Os IDs abaixo são dados de exemplo, uma vez que os testes usam os identificadores gerados pelas bases temporárias.

### Cadernos trocados (T01)

O exame `42` é de Matemática A (`course_id` `7`). A Ana (`1`) e o Bruno (`2`) têm o papel `Student`, estão associados à disciplina e estão inscritos no exame. Cinco professores têm o papel `Professor` e estão associados à mesma disciplina. Cada professor corrige uma única questão e dois professores partilham a primeira questão entre os dois cadernos, permitindo que cada aluno tenha um relator elegível. O Printing emitiu `701` e `702` para o exame `42`.

| Aluno | Caderno previsto na encomenda | Caderno entregue e registado | Notas Q1–Q4 do caderno entregue | Resultado esperado |
| --- | --- | --- | --- | --- |
| Ana (`1`) | `701` | `702` | 3, 0, 4, 2 | Nota `9` e PDF do `702` |
| Bruno (`2`) | `702` | `701` | 2, 1, 3, 2 | Nota `8` e PDF do `701` |

1. O vigilante envia `exam_id`, `civil_id_number` e o texto do QR no campo `qr` em `POST /exam-presence/api/presences`. Neste exemplo, envia `702:7` para a Ana e `701:7` para o Bruno. O Exam Presence extrai o identificador do caderno e o da disciplina, pede ao Proxy que obtenha o `student_id` do User e consulta o Admin para confirmar a inscrição e o caderno. O Admin consulta o Printing por XML-RPC com `get_sheet_exam(sheet_id)`. Cada entrega nova devolve `201` com `exam_id`, `student_id`, `sheet_id` e `registered_at`.
2. O Correction lê os QR antes de os ocultar, ignora as capas na correção e identifica as quatro questões de cada caderno, mesmo fora de ordem. Cada professor recebe a sua página pelo `answer_id`, com os campos da correção. O Correction sincroniza com o Grades pela referência `(exam_id, sheet_id, question_number)`, com `grade` e `revision`.
3. Nas duas sessões de aluno, o caminho do PDF tem o mesmo `exam_id`. O Grades obtém a conta da sessão, confirma a inscrição e consulta o Exam Presence por `(exam_id, student_id)`. Recebe `702` para a Ana e `701` para o Bruno. Usa esse ID para escolher as notas e pedir ao Correction o PDF correspondente. A propriedade do caderno vem da entrega registada.

4. Antes da publicação agendada, os resultados e PDFs ficam indisponíveis. Após a publicação, cada aluno vê o total previsto e as quatro páginas do caderno que entregou, verificadas com marcas visuais e os comentários da correção. Ambos pedem revisão pelo portal e o administrador atribui a cada caderno o professor que não o corrigiu. A nota original permanece visível até à quarta avaliação da revisão. Os totais revistos são 12 para Ana e 11 para Bruno, com os respetivos PDFs atualizados e as notas originais preservadas no Correction.
5. O dashboard apresenta 2 inscritos, 2 presentes, 2 PDFs completos (um ficheiro por caderno), 0 PDFs por rever e 2 cadernos corrigidos. Os eventos JSONL correspondem aos registos SQLite do Log e identificam os utilizadores responsáveis pelas operações internas verificadas.

O teste usa HTTP, cookies e redirecionamentos reais entre oito processos Flask, sem usar os dados existentes. O relógio de exame é controlado pelo teste, as presenças enviam os QR lidos dos PDFs emitidos e as páginas são rasterizadas para simular a digitalização. A interação visual num navegador ou telemóvel e a digitalização com scanner físico não fazem parte deste ensaio automatizado.

### QR de outro exame (C03, T02)

O vigilante seleciona o exame `42` de Matemática A para a Ana, que está inscrita, e lê o QR `703:7`. O navegador aceita a leitura porque a disciplina `7` coincide com a da prova selecionada. Ao registar a presença, envia `qr: "703:7"`. O Printing informa o Admin de que o caderno `703` pertence ao exame `43`, também da disciplina `7`. O Exam Presence devolve `422` com `{"error":"sheet_exam_mismatch"}` e preserva qualquer presença já registada.

### Tentativa de obter o PDF de outro aluno (D13, T02)

1. Na sessão da Ana, `GET /grades/results/42/resolution.pdf` devolve o PDF do `702`. O Grades usa `student_id` `1` do contexto autenticado.
2. Acrescentar `?student_id=2` ou `?sheet_id=701` ao URL dá `400` com `{"error":"invalid_query"}`. O Grades rejeita o pedido antes de consultar o ficheiro no Correction.
3. Pedir `GET /correction/internal/exams/42/sheets/701/correction.pdf` ao Proxy dá `404`. O endpoint de PDF do Correction aceita chamadas internas do Grades, depois de este confirmar a inscrição e a entrega. A sessão do aluno dá acesso à operação pública de ST_3.

### Falhas, repetições e recuperação (T02)

O teste usa dois exames da mesma disciplina, dois alunos, cinco professores e oito processos independentes. Os QR são lidos dos PDFs emitidos, a digitalização é rasterizada e os pedidos usam HTTP real.

| Caso | Resultado verificado |
| --- | --- |
| Presença antes da hora, QR de outro exame e conflitos de associação | Pedidos recusados; repetir uma presença válida devolve o mesmo registo e conserva as duas presenças. |
| QR de outro exame na digitalização, PDF repetido e página Q4 em falta | O PDF do exame errado é recusado. O reenvio idêntico conserva as respostas e notas. O caderno incompleto não entra em correção e o agendamento fica bloqueado até à recuperação e correção do caderno. |
| Grades indisponível durante uma correção | A nota fica guardada no Correction por sincronizar. O dashboard indica como indisponível a contagem afetada. Após reiniciar o Grades, o administrador repete o envio no portal. Reenviar uma nota com a mesma versão conserva o registo, uma versão antiga não altera a nota mais recente e um valor diferente com a mesma versão devolve `409`. |
| Acesso direto ou por URL de outro utilizador | Os serviços protegidos recusam pedidos sem autorização. Um professor só acede às respostas atribuídas e o aluno só consulta os próprios resultados e PDFs. Os endpoints internos não estão disponíveis através do Proxy. |
| Publicação e revisão | O pedido de revisão anterior à publicação e o pedido repetido são recusados. Um professor que corrigiu o caderno é recusado como relator e o professor elegível pode concluir as quatro avaliações. O total de Ana passa de 9 para 12 e o de Bruno mantém-se em 8. |
| Dashboard e Log | O dashboard final apresenta 2 inscritos, 2 presentes, 2 PDFs completos, 1 PDF histórico por rever e 2 cadernos corrigidos no primeiro exame. Ao interromper o Log, as operações continuam disponíveis. Depois do reinício, novos eventos são registados e o ficheiro JSONL é reconciliado com SQLite. A tentativa de aceder a uma URL inexistente com sessão válida fica associada ao utilizador autenticado. |

O T02 detetou e corrigiu uma falha de identificação no Proxy: os pedidos a uma rota inexistente devolviam `404` sem associar o `user_id` da sessão ao evento. A consulta da identidade para registo é agora feita também para estas rotas, sem alterar a sessão.
