# Correction Service

Serviço Flask da Parte 1 para carregar digitalizações de exames, atribuir
professores às questões e guardar notas e comentários. Usa SQLAlchemy e uma
base de dados SQLite própria, criada automaticamente em `corrections.sqlite`.

As páginas da Parte 1 servem para execução local. Na Parte 2, o Proxy valida a
sessão do professor e dá acesso à lista das respostas que lhe foram atribuídas.
A consulta de correções não identifica alunos.

## Executar

Na raiz do projeto, em PowerShell, com o ambiente virtual `venv`:

```powershell
.\venv\Scripts\python.exe -m pip install -r correction_service\requirements.txt
.\venv\Scripts\python.exe correction_service\cs_app.py
```

Abrir <http://127.0.0.1:5004>. O servidor inicia em modo de desenvolvimento.

Para usar **Respostas por corrigir** no portal, define `CORRECTION_PROXY_SECRET`
com a mesma chave aleatória nos ambientes do Proxy e do Correction antes de
os iniciar. O Proxy usa essa chave para assinar o identificador da sessão e o
Correction aceita a assinatura durante 60 segundos. Usa uma única chave
gerada localmente, por exemplo com este comando PowerShell:

```powershell
.\venv\Scripts\python.exe -c "from secrets import token_urlsafe; print(token_urlsafe(32))"
```

## Páginas e endpoints

| URL | Métodos | Função |
| --- | --- | --- |
| `/` | GET | Cartões de resumo e de ação, respostas pendentes e progresso da correção. |
| `/assignments` | GET, POST | AD_4. Listar a carga de correção, distribuir respostas automaticamente ou atribuir manualmente uma questão. |
| `/assignments/success` | GET | Confirmar a atribuição e apresentar a listagem de professores. |
| `/scans/upload` | GET, POST | AD_5: carregar e processar um PDF. |
| `/answers` | GET | PR_1: listar respostas por corrigir. |
| `/internal/professors/answers` | GET | Listar as respostas pendentes do professor identificado no pedido assinado pelo Proxy. |
| `/internal/professors/answers/corrected` | GET | Listar as respostas já corrigidas das questões atribuídas ao professor identificado pelo Proxy. |
| `/internal/professors/answers/<id>/page.pdf` ou `.png` | GET | Entregar a página anonimizada quando a questão pertence ao professor identificado pelo Proxy. |
| `/internal/professors/answers/<id>/correct` | GET, POST | Apresentar o formulário e guardar a nota e o comentário para o professor atribuído. |
| `/internal/professors/answers/<id>/correct/success` | GET | Apresentar a confirmação da correção ao professor atribuído. |
| `/answers/<id>/correct` | GET, POST | PR_2: visualizar a resposta e guardar ou editar a correção. |
| `/answers/corrected` | GET | PR_3: listar respostas corrigidas. |
| `/answers/corrected/success` | GET | Confirmar a correção e apresentar as respostas corrigidas. |
| `/scans` | GET | ST_3 parcial: consultar digitalizações e correções. |
| `/scans/success` | GET | Confirmar o upload e apresentar as digitalizações e correções. |
| `/answers/<id>/page.pdf` | GET | Consultar a página processada em PDF. |
| `/answers/<id>/page.png` | GET | Consultar a imagem processada. |
| `/scans/<id>/original.pdf` | GET | Descarregar o PDF original. |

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
exame. O serviço forma um grupo por questão e distribui as respostas livres
pelos professores desse grupo, começando por quem tem menos respostas
atribuídas. Com 100 alunos e 14 professores, duas questões ficam com quatro
professores, com 25 respostas cada. As outras duas ficam com três professores,
com 33 ou 34 respostas cada. Se faltarem professores para formar um grupo,
as respostas das questões sem grupo ficam livres.

A tabela mostra a carga por professor e por questão. A contagem inclui respostas
pendentes e corrigidas. Uma nova submissão distribui apenas respostas livres,
respeitando as questões a que os professores já estão afetos.

A atribuição manual reserva as respostas sem atribuição automática de uma
questão para um professor. O limite de uma questão por professor no exame
aplica-se em conjunto às atribuições manuais e automáticas. Uma atribuição
idêntica conserva os dados. A troca do professor fica bloqueada a partir
da primeira resposta avaliada da questão, incluindo uma nota zero.

Cada resposta tem um único corretor. A fila do professor, o acesso
aos ficheiros e a gravação da nota usam essa atribuição. Sem professor,
a rota de correção devolve `409` e a listagem apresenta a opção de atribuir.
Os PDFs e imagens das respostas continuam disponíveis para consulta.

As mensagens seguem o padrão do User Service: `get_error_message()` traduz os
códigos de erro num dicionário e o template recebe as variáveis `error` ou
`success`, sem `flash()`, sessões Flask ou `SECRET_KEY`.
Os erros mantêm o utilizador no formulário e preservam os campos preenchidos;
no upload, é necessário selecionar novamente o ficheiro.
Após sucesso, há um redirecionamento para a rota de confirmação correspondente.
No upload, `count` indica o número de páginas, por exemplo `/scans/success?count=4`.
A confirmação permanece após atualizar e pode ser aberta diretamente pelo URL.
As rotas normais das listagens não apresentam mensagens de sucesso.

## Processamento e correção

- O serviço agrupa as páginas pelo `sheet_id` lido no QR e ordena as respostas
  de cada caderno pelos números 1 a 4. A capa tem só o `sheet_id`, é opcional na
  digitalização e fica excluída das páginas de correção, mesmo se chegar fora de ordem.
- Uma página sem QR legível, um QR inválido ou QR diferentes na mesma página
  impedem o upload. O serviço verifica cada caderno e indica o seu ID e o número
  das páginas em falta ou repetidas. Estas verificações abrangem os cadernos
  identificados no ficheiro. A confirmação de que pertencem ao exame requer
  a integração REST do plano de trabalho (C02/D06).
- O PDF original é preservado. As páginas usadas para correção são guardadas
  como PDF e PNG, com os QR codes detetados cobertos a cinzento.
  Antes de ocultar os códigos, normaliza-se a rotação das páginas sem alterar
  a sua aparência, para que a cobertura também funcione em páginas rodadas.
  A deteção combina a página completa com regiões sobrepostas e deteção de
  códigos individuais, incluindo códigos repetidos que a análise global pode omitir.
- A nota deve ser finita e não negativa, sem máximo definido. O comentário é
  opcional. Guardar uma nota, incluindo zero, marca a resposta como corrigida.
  Não se calcula a nota final do exame.

O limite de upload é 50 MB. PDFs vazios, inválidos ou protegidos por password
são rejeitados. O upload é guardado numa única transação após o processamento.
Os IDs nos URLs devem ser inteiros positivos de 64 bits; valores fora desse
intervalo e registos inexistentes devolvem 404.

## Estrutura e dados

| Ficheiro | Conteúdo |
| --- | --- |
| `cs_app.py` | Configuração, rotas e processamento dos PDFs. `read_page_qr_codes()` lê os QR e localiza as áreas a ocultar. `group_scan_pages()` valida cada caderno e associa as páginas às respetivas questões. |
| `correction_data.py` | Modelos `ProfessorAssignment`, `ExamCorrectionPdf` e `QuestionCorrection`: atribuições, PDFs originais, páginas e correções. |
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
