# Correction Service

Serviço Flask para carregar digitalizações de exames, atribuir professores
às questões e sincronizar as notas com o Grades. Usa SQLAlchemy e uma
base de dados SQLite própria, criada automaticamente em `corrections.sqlite`.

O Proxy valida a sessão e envia uma autorização assinada ao Correction.
O professor acede à lista das respostas que lhe foram atribuídas.
A consulta de correções não identifica alunos.

## Executar

Na raiz do projeto, em PowerShell, com o ambiente virtual `venv`:

```powershell
.\venv\Scripts\python.exe -m pip install -r correction_service\requirements.txt
.\venv\Scripts\python.exe correction_service\cs_app.py
```

Depois de iniciar o serviço, abre o portal no Proxy em <http://127.0.0.1:5000>.
Em execução local, o Proxy cria a credencial partilhada automaticamente quando
os serviços correm na mesma cópia do projeto. Numa instalação distribuída,
usa o mesmo valor de `CORRECTION_PROXY_SECRET` nos dois serviços. O Correction
aceita as assinaturas durante 60 segundos.

A credencial do Log é gerada automaticamente em execução local. O serviço usa
`LOG_SERVICE_URL` (por omissão `http://127.0.0.1:5007`) para registar as chamadas ao Admin, Proxy, Exam Presence
e Grades, incluindo o utilizador autenticado responsável.

## Páginas e endpoints

| URL | Métodos | Função |
| --- | --- | --- |
| `/` | GET | Cartões de resumo e de ação, respostas pendentes e progresso da correção. |
| `/grades/retry` | POST | D11. Reenviar as notas pendentes a partir do painel de administração. |
| `/assignments` | GET, POST | AD_4. Listar a carga de correção, distribuir respostas automaticamente ou atribuir manualmente uma questão. |
| `/assignments/success` | GET | Confirmar a atribuição e apresentar a listagem de professores. |
| `/results/publication` | GET, POST | Consultar entregas, registar ocorrências e agendar a publicação. |
| `/reviews` | GET, POST | Consultar pedidos e atribuir cada caderno a um professor relator. |
| `/scans/upload` | GET, POST | AD_5: carregar e processar um PDF. |
| `/answers` | GET | PR_1: listar respostas por corrigir. |
| `/answers/<id>/correct` | GET, POST | PR_2: visualizar a resposta e guardar ou editar a correção. |
| `/answers/corrected` | GET | PR_3: listar respostas corrigidas. |
| `/answers/<id>/correct/success` | GET | Confirmar a gravação ao professor atribuído. |
| `/review-answers` | GET | Listar questões de revisão atribuídas ao professor. |
| `/review-answers/<id>/correct` | GET, POST | Consultar anonimamente e guardar a segunda correção. |
| `/review-answers/<id>/page.pdf` ou `.png` | GET | Consultar a página anonimizada atribuída para revisão. |
| `/scans` | GET | Consultar digitalizações e correções como administrador. |
| `/scans/success?scan_id={id}` | GET | Confirmar o resultado da digitalização guardada. |
| `/answers/<id>/page.pdf` | GET | Consultar a página processada em PDF. |
| `/answers/<id>/page.png` | GET | Consultar a imagem processada. |
| `/scans/<id>/original.pdf` | GET | Descarregar o PDF original. |
| `/scans/<id>/validation.csv` | GET | Descarregar o relatório completo de validação como administrador. |
| `/internal/exams/<exam_id>/release-state` | GET | Servir ao Grades o estado de publicação e revisão do exame/caderno. |
| `/internal/exams/<exam_id>/sheets/<sheet_id>/review-request` | POST | Registar, a pedido do Grades, uma revisão do próprio aluno. |
| `/internal/exams/<exam_id>/sheets/<sheet_id>/correction.pdf` | GET | Servir ao Grades as quatro respostas anonimizadas com as classificações e comentários finais. |
| `/internal/exams/<exam_id>/scan-stats` | GET | E01: devolver ao Admin as contagens de PDFs completos e assinalados para revisão. |

O endpoint E01 exige a autorização assinada de administrador usada pelas outras
rotas administrativas. Conta cada PDF uma vez: `complete_pdf_count` inclui
registos sem problemas de revisão; `missing_pages_pdf_count` inclui registos
assinalados para revisão por página em falta ou outro problema da digitalização.

A página inicial usa contagens reais da base de dados, calculadas por
`get_correction_summary()`, e apresenta atalhos para as funcionalidades do serviço.
O progresso corresponde às respostas corrigidas sobre o total de respostas;
uma nota zero também conta como correção. Sem digitalizações, apresenta um
convite para carregar o primeiro PDF. O layout adapta-se a ecrãs pequenos.

Na atribuição, o seletor de exame mostra a disciplina, a data e a hora obtidas
por `GET /internal/exams` do Admin. Define `CORRECTION_ADMIN_URL` se o Admin
estiver noutro endereço. Por omissão, usa `http://127.0.0.1:5002`.
Ao escolher um exame, o formulário mostra os professores associados à sua
disciplina. O Correction pede a lista ao Proxy, que a obtém do User Service.
`CORRECTION_PROXY_URL` usa `http://127.0.0.1:5000` por omissão. Com os serviços
locais na mesma cópia do projeto, o Proxy cria a credencial automaticamente.
Em cada submissão, o Correction volta a consultar os professores elegíveis
para a disciplina que o Admin associa ao exame. Um professor inelegível ou
uma tentativa de distribuir com a lista vazia dá `422`. Uma falha da consulta
dá `503`. Em ambos os casos, as atribuições existentes são preservadas.

Depois de carregar as digitalizações, seleciona o exame e clica em
**Atribuir Professores**. Cada professor fica afeto a uma única questão do
exame. O serviço forma um grupo por questão e equilibra as respostas pendentes
pelos professores desse grupo, considerando a carga já corrigida. Com 100 alunos e 14 professores, duas questões ficam com quatro
professores, com 25 respostas cada. As outras duas ficam com três professores,
com 33 ou 34 respostas cada. Se faltarem professores para formar um grupo,
as respostas das questões sem grupo ficam livres.

A tabela mostra a carga por professor e por questão. A contagem inclui respostas
pendentes e corrigidas. Uma nova submissão adiciona os novos professores
elegíveis aos grupos e redistribui as respostas pendentes, respeitando as
questões a que os professores já estão afetos. Com 100 alunos, 16 professores
e nenhuma correção terminada, a carga inicial é de 25 respostas por professor.
Se forem acrescentados 24 professores e repetida a distribuição, cada um dos
40 professores fica com 10 respostas. As respostas já corrigidas conservam
as notas e o professor original.

A atribuição manual tem duas operações:

- **Redistribuir questão** (`action=rebalance`): acrescenta um professor ao
  grupo existente e equilibra a carga entre professores elegíveis, considerando
  as respostas já avaliadas e redistribuindo apenas as pendentes. Sempre que
  possível, conserva as atribuições já existentes para reduzir as transferências.
- **Atribuir resposta** (`action=assign_sheet`): recebe também `sheet_id` e
  altera exclusivamente a resposta pendente dessa questão e desse caderno.
  Uma resposta já avaliada, incluindo uma nota zero, fica bloqueada.

O limite de uma questão por professor no exame aplica-se às operações manuais
e automáticas. `ProfessorAssignment` guarda os membros por exame e professor,
incluindo os que fiquem temporariamente sem respostas. Cada resposta é atribuída
explicitamente em `QuestionCorrection.professor_id` quando o administrador executa
uma operação de atribuição. As novas digitalizações ficam por atribuir, mesmo
quando já existe um grupo para a questão. A distribuição automática repetida usa
os membros existentes e os novos professores elegíveis, mantendo as respostas
avaliadas e equilibrando as pendentes. Após alterações ao
modelo, a base SQLite do Correction é recriada com o procedimento de limpeza do
projeto.

O Correction exige uma assinatura de Administração para as páginas de gestão
e para descarregar o PDF original. As filas, a consulta dos ficheiros e a
gravação de notas exigem a assinatura do professor para a operação em causa.
Um pedido sem assinatura válida recebe `403`. Uma resposta que ainda esteja
por atribuir ou pertença a outro professor recebe `404`.

As filas de respostas por corrigir e corrigidas mostram a disciplina (consultada
no catálogo do Admin), a questão, a nota, o comentário e as opções de correção.
Se a consulta falhar ou o exame não constar do catálogo, a disciplina aparece
como «Indisponível». A tabela administrativa mantém os identificadores das
digitalizações, respostas e professores.

Ao abrir ou guardar a correção, o Correction consulta
`GET /internal/exams/{exam_id}` no Admin. O professor introduz uma
percentagem entre 0 e 100, inclusive. O Correction converte-a em pontos
usando a cotação da pergunta: 50% de uma pergunta de 60 pontos corresponde
a 30 pontos, e 50% de uma pergunta de 4,5 pontos corresponde a 2,25 pontos.
O formulário apresenta a cotação da pergunta como referência e limita a
percentagem a `max="100"`.

O servidor verifica a cotação com base no exame e na pergunta da resposta.
Se a consulta falhar ou devolver dados incoerentes, o formulário fica em
modo de leitura e a página devolve `503`. Após uma tentativa de gravação,
o professor pode usar **Tentar guardar novamente** com a percentagem e o comentário
que submeteu. A revisão anterior mantém-se até uma gravação válida.

Na D11, o Correction guarda a nota e a respetiva `grade_revision` na mesma
transação. A primeira nota, incluindo zero, recebe a revisão 1. Alterar o
valor aumenta a revisão. Uma alteração apenas ao comentário conserva a
revisão. `corrected_at` guarda a data UTC da primeira correção válida.
Quando a nota em pontos muda, `previous_grade` conserva o valor imediatamente
anterior, incluindo zero. A primeira classificação deixa esse campo vazio.
Editar apenas o comentário ou repetir a mesma nota preserva ambos os atributos.
A nota está pendente de envio enquanto `grade_revision` for superior
a `synced_grade_revision`, que representa a última revisão confirmada pelo Grades.
O valor enviado ao Grades é a nota convertida em pontos; a percentagem fica
guardada no Correction para voltar a apresentar a correção. Depois de guardar,
o Correction envia a nota e a revisão por REST. Só uma
resposta `204` confirma a revisão enviada. Se o pedido falhar, a nota fica
pendente de envio e o professor vê esse estado na página da correção.

No painel de administração do Correction, **Reenviar notas pendentes** usa as
revisões já guardadas. Se o Grades estiver indisponível, o envio termina e o
painel mostra quantas notas continuam pendentes. O administrador pode repetir a
operação depois de recuperar a ligação, mesmo após reiniciar os serviços.

`CORRECTION_GRADES_URL` usa `http://127.0.0.1:5006` por omissão. O Grades cria
a credencial local automaticamente quando os dois serviços correm na mesma
cópia do projeto. Numa instalação distribuída, configura o endereço do Grades
e o mesmo `GRADES_CORRECTION_SECRET` nos dois serviços.

A rota interna de resolução só aceita o Grades com `GRADES_CORRECTION_SECRET`.
Confirma que as quatro questões foram avaliadas e que a revisão mais recente
de cada nota foi sincronizada antes de devolver o PDF. Cada questão ocupa uma
página, mantendo a resposta anonimizada e acrescentando a classificação e o
comentário numa coluna lateral. Uma credencial inválida dá `403`; correções
incompletas dão `409`; sem segredo configurado dá `503`.

As mensagens seguem o padrão do User Service: `get_error_message()` traduz os
códigos de erro num dicionário e o template recebe as variáveis `error` ou
`success`, sem `flash()`, sessões Flask ou `SECRET_KEY`.
Os erros mantêm o utilizador no formulário e preservam os campos preenchidos;
no upload, é necessário selecionar novamente o ficheiro.
Após sucesso, há um redirecionamento para a rota de confirmação correspondente.
A confirmação do upload usa o ID da digitalização, por exemplo
`/scans/success?scan_id=1`. O número de respostas é lido da base de dados.
A confirmação permanece após atualizar e pode ser aberta diretamente pelo URL.
As rotas normais das listagens não apresentam mensagens de sucesso.

## Publicação e revisão de notas

Na página de atribuições, abre **Cadernos entregues e ocorrências**. O Exam Presence
devolve os IDs dos cadernos entregues. O Correction espera pelo prazo de presenças
estabelecido no Admin antes do agendamento. Novas entregas após o prazo são
recusadas; reenvios idênticos continuam a ser aceites.

A consulta usa `CORRECTION_EXAM_PRESENCE_URL` (por omissão `http://127.0.0.1:5005`)
e a credencial interna do Exam Presence, disponível localmente através do Proxy.

Para agendar uma data futura, os cadernos com presença registada devem estar
corrigidos e sincronizados ou ter uma ocorrência que permita a publicação.
Os cadernos digitalizados sem presença exigem confirmação de exclusão após o
fecho das presenças. As páginas não identificadas exigem confirmação de análise.
O agendamento pode ser alterado ou cancelado antes da data e é guardado em UTC.

`ScannedSheet` guarda o resultado da validação de cada caderno num PDF
específico, incluindo a prontidão para correção e os problemas detetados.
`SheetIncident` guarda uma ocorrência por exame e caderno, mesmo quando ainda
não existe uma digitalização:

- `unknown`: o caderno consta do PDF mas não tem presença registada. O original
  fica guardado e nenhuma resposta desse caderno é disponibilizada para correção.
  Se a presença for registada antes do fecho, reenviar o mesmo PDF permite
  revalidar o caderno sem duplicar o scan. Após o fecho, o administrador pode
  confirmar a exclusão da publicação. O campo `confirmed` regista essa decisão.
- `incomplete`: um caderno entregue tem questões em falta num PDF identificável.
  A ocorrência é criada automaticamente. A digitalização completa antes da
  publicação elimina a ocorrência e exige a correção das respostas.
- `lost`: após o fecho das presenças e a análise das páginas não identificadas,
  o botão **Concluir digitalizações e identificar extraviados** regista os
  cadernos entregues que ainda não aparecem em nenhum PDF nem têm respostas.
- `damaged`: um problema que o administrador identifica na análise física ou
  digital do caderno, ou que o professor comunica através de **Assinalar
  caderno como danificado** na página de uma resposta por corrigir. O campo
  `reported_answer_id` identifica a resposta reportada pelo professor, quando
  existe. O mesmo bloqueio aplica-se ao dano registado diretamente pelo
  administrador, que fica confirmado desde o registo. O campo `resolved`
  identifica uma ocorrência cuja correção já foi retomada após a publicação.
  As correções pendentes
  desse caderno ficam suspensas até decisão do administrador; as notas já
  guardadas permanecem. Em **Cadernos entregues e ocorrências**, o administrador
  consulta o PDF, confirma o dano para permitir a publicação dos restantes
  resultados ou autoriza a retoma da correção. Um novo PDF validado pode
  substituir as páginas ainda por corrigir, mantendo a suspensão até essa autorização.
  Se o QR não permitir identificar a página, o problema fica registado no PDF
  para análise, pois não é possível determinar de forma inequívoca o caderno afetado.

O administrador também pode registar ou alterar manualmente as ocorrências
dos cadernos entregues após o fecho das presenças. A associação automática de
um caderno sem titular ao único aluno inscrito sem presença fica por definir.

A publicação é adiada enquanto faltarem confirmações das notas dos cadernos
regulares. Os cadernos com ocorrência por resolver apresentam apenas
«Resultado indisponível» ao aluno. Podem ser digitalizados posteriormente,
corrigidos e sincronizados, mantendo a data de publicação dos restantes. O prazo
de sete dias desse aluno conta desde a publicação efetiva do seu próprio resultado.

O Grades confirma inscrição e presença antes de pedir revisão do caderno. O
Correction guarda o pedido pelo par exame/caderno e atribui um professor relator
da disciplina, diferente dos quatro corretores originais do caderno. O relator
revê as quatro questões em páginas anonimizadas. As notas e comentários originais
ficam em QuestionCorrection e os revistos em QuestionReview. Cada questão da
revisão tem `reviewed_at`, a data UTC da primeira avaliação pelo relator, e
`previous_grade`, a nota da revisão anterior à última alteração, se existir.
A primeira nota do relator mantém esse campo vazio porque a classificação
original permanece em QuestionCorrection.

Quando as quatro questões estão revistas, o Correction prepara e guarda o PDF
revisto em ReviewRequest e envia as notas por PUT
`/internal/exams/{exam_id}/sheets/{sheet_id}/review`. O Grades atualiza as quatro
notas e marca-as como revistas na mesma transação. Por essa marca escolhe
`version=original` ou `version=review` no pedido interno do PDF. Uma confirmação
HTTP perdida deixa o envio disponível para repetir, e o PDF da revisão já está
pronto para ser servido. Se o PDF revisto não puder ser preparado, o relator
pode corrigir os comentários antes do envio.

## Processamento e correção

- O serviço agrupa as páginas pelo `sheet_id` lido no QR e ordena as respostas
  de cada caderno pelos números 1 a 4. A capa usa `sheet_id:course_id`, é opcional
  na digitalização e fica excluída das páginas de correção, mesmo fora de ordem.
- Em **Digitalizações e correções**, o administrador vê o total de problemas
  e de cadernos validados por PDF. **Ver problemas** mostra até três ocorrências
  e começa fechado, inclusive na confirmação do upload. **Descarregar relatório
  completo (CSV)** inclui todos os problemas e instruções, com as questões em
  falta e as duas posições de cada página repetida. O relatório também inclui o
  estado dos cadernos sem problemas próprios. Se um caderno tiver um problema,
  as suas respostas ficam em revisão e os restantes cadernos validados entram
  na fila de correção. Uma página com QR ilegíveis fica registada para revisão
  sem bloquear os cadernos com quatro questões identificadas e sem problemas
  próprios. Se os QR de uma página forem contraditórios, os cadernos identificados
  por esses QR também ficam retidos. A análise das páginas não identificadas
  continua a ser necessária antes de agendar a publicação.
- Antes de guardar, o Correction consulta `GET /internal/exams/{exam_id}/sheets/{sheet_id}`
  no Admin uma vez por caderno. O Admin confirma a pertença ao exame no Printing
  via XML-RPC. O Correction compara a disciplina devolvida com a dos QR. Um exame
  ou caderno desconhecido dá `404`. Um caderno de outro exame ou disciplina dá
  `422`. Indisponibilidade ou resposta inválida dá `503`. Uma falha nesta
  confirmação impede o registo do lote. Quando nenhuma página permite identificar
  um caderno, o Correction confirma a existência do exame antes de registar o PDF
  para revisão.
- O PDF original, o estado de cada caderno e as respostas validadas são guardados
  na mesma transação. As respostas em revisão são consultadas no PDF original.
- Reenviar o mesmo ficheiro para o mesmo exame abre o registo existente. A
  comparação usa o SHA-256 do PDF e funciona quando o ficheiro tem outro nome.
  Se um novo PDF contiver respostas já registadas, o serviço identifica-as pelo
  exame, caderno e questão. Guarda o novo original e disponibiliza apenas as
  respostas novas, preservando as imagens, atribuições e correções existentes.
- O PDF original é preservado. As páginas usadas para correção são guardadas
  como PDF e PNG, com as quatro zonas de QR do modelo de impressão cobertas
  a cinzento, incluindo uma margem adicional para variações da digitalização.
  As caixas detetadas pelo OpenCV também são ocultadas. Assim, a cobertura
  dos cantos não depende de o leitor conseguir detetar as quatro cópias.
  Antes de ocultar os códigos, normaliza-se a rotação das páginas sem alterar
  a sua aparência, para que a cobertura também funcione em páginas rodadas.
  A deteção combina a página completa com regiões sobrepostas e deteção de
  códigos individuais, incluindo códigos repetidos que a análise global pode omitir.
  As páginas guardadas antes desta alteração recebem a cobertura adicional
  quando um professor ou relator abre o PDF ou PNG.
- A percentagem deve ser finita e estar entre 0 e 100. O Correction converte-a
  para pontos usando a cotação da pergunta. O comentário é opcional e tem um
  limite de 1000 caracteres e 10 linhas, na correção inicial e na revisão. O
  formulário atualiza a contagem de caracteres durante a escrita. O Correction
  verifica também se o texto cabe no PDF antes de guardar. Guardar
  uma percentagem, incluindo zero, marca a resposta como corrigida.
  Não se calcula a nota final do exame.

O limite de upload é 50 MB. PDFs vazios, inválidos ou protegidos por password
são rejeitados. O upload é guardado numa única transação após o processamento.
Os IDs nos URLs devem ser inteiros positivos de 64 bits; valores fora desse
intervalo e registos inexistentes devolvem 404.

## Estrutura e dados

| Ficheiro | Conteúdo |
| --- | --- |
| `cs_app.py` | Configuração, rotas e processamento dos PDFs. `read_page_qr_codes()` lê os QR e localiza as áreas a ocultar. `group_scan_pages()` agrupa as páginas pelas questões e recolhe problemas de identificação. |
| `correction_data.py` | Modelos `ProfessorAssignment`, `ExamCorrectionPdf`, `ScannedSheet`, `QuestionCorrection`, `ExamPublication`, `SheetIncident`, `ReviewRequest` e `QuestionReview`: atribuições, grupos, resultados, ocorrências, pedidos e avaliações de revisão. |
| `templates/` | Formulários, listagens e visualização das respostas. |

`CORRECTION_DATABASE_URL` permite alterar a ligação à base de dados.
Por omissão, usa-se o SQLite na pasta do serviço.

As novas bases incluem restrições de unicidade para os pares exame/questão e
exame/professor.

Cada resposta guarda o `sheet_id` e o `question_number` lidos no QR. O par é
único dentro de cada digitalização. As listagens são ordenadas por digitalização,
`sheet_id` e questão e apresentam os identificadores locais da digitalização
e da resposta.

Para experimentar, inicia o serviço com uma base criada após o `clean.py` e
carrega um PDF gerado pelo Printing atual. O `Exam-resolution.pdf` fornecido
com o projeto usa os QR da Parte 1.

Os testes usam bases temporárias e inicializam o módulo com uma base em memória,
sem criar nem modificar `correction_service/corrections.sqlite`. Cobrem páginas
intercaladas, em falta ou duplicadas, bem como a ocultação dos QR em páginas
rodadas nas versões PDF e PNG.
