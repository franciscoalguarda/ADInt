# User Service

Aplicação Flask para gerir os utilizadores do sistema de correção de exames.
Implementa as funcionalidades da primeira parte do projeto:

- **SU_1:** listar os utilizadores e os respetivos papéis.
- **SU_2:** adicionar um utilizador através de um formulário.
- **SU_3:** importar vários utilizadores através de um ficheiro CSV.

As páginas de gestão da Parte 1 ainda são acessíveis sem autenticação. Na Parte 2,
a A02 disponibiliza a validação REST das credenciais para o Proxy.

## Executar

São necessários Python, Flask e SQLAlchemy. O Werkzeug, utilizado para gerar
os hashes das passwords, é instalado como dependência do Flask.

Na raiz do projeto, em PowerShell, cria um ambiente virtual caso ainda não exista:

```powershell
python -m venv venv
```

Instala as dependências e inicia o serviço:

```powershell
.\venv\Scripts\python.exe -m pip install -r user_service\requirements.txt
.\venv\Scripts\python.exe user_service\us_app.py
```

Abre [http://127.0.0.1:5001](http://127.0.0.1:5001) no navegador.
O serviço é iniciado em modo de desenvolvimento, com `debug=True`.

## Páginas

| Caminho | Métodos | Funcionalidade |
| --- | --- | --- |
| `/` | GET | Página inicial com cartões de ação, total de utilizadores e contagens por papel. |
| `/list_users` | GET | SU_1: listar contas por ordem de identificador, com nome, funções, disciplinas e número de Cartão de Cidadão dos alunos. |
| `/list_users/sucess` | GET | Listar utilizadores com a confirmação de adição ou importação. |
| `/users/add` | GET, POST | SU_2: apresentar o formulário e adicionar um utilizador. |
| `/users/bulk-add` | GET, POST | SU_3: apresentar o formulário e importar um CSV. |
| `/internal/professors?course_id={course_id}` | GET | D05: listar os professores associados à disciplina. |
| `/internal/students?course_id={course_id}` | GET | Listar os IDs internos dos alunos associados à disciplina para a inscrição rápida no Admin. |
| `/internal/users/eligibility` | POST | Consultar em lote a existência, o papel e a associação à disciplina. |

## Autenticação REST (A02)

O Proxy vai usar `POST /internal/authenticate` para validar as credenciais no User
Service. A gestão da sessão do portal pertence à A03. O pedido deve ter
`Content-Type: application/json` e conter exatamente dois campos.

| Campo | Formato |
| --- | --- |
| `user_id` | Texto com dígitos de `0` a `9` e valor entre `1` e `9223372036854775807`. O formato de texto permite transportar IDs de 64 bits sem perder precisão em JavaScript. |
| `password` | Texto não vazio, comparado com a palavra-passe da conta incluindo os espaços introduzidos. |

| HTTP | Resposta JSON |
| --- | --- |
| `200 OK` | `user_id` como texto decimal e `roles` com todos os papéis da conta, por ordem alfabética. |
| `400 Bad Request` | `{"error":"invalid_request"}` para JSON malformado, campos em falta ou adicionais, tipos inválidos ou ID fora do intervalo. |
| `401 Unauthorized` | `{"error":"invalid_credentials"}` para conta desconhecida ou palavra-passe incorreta. |

O User verifica a palavra-passe com `check_password_hash`. Para uma conta
desconhecida, usa um hash auxiliar em memória para reduzir a diferença de tempo
entre as duas falhas. Em caso de sucesso, a resposta contém apenas o ID e os
papéis atribuídos à conta.

Para experimentar, inicia o serviço com uma base vazia e importa
[test_users.csv](test_users.csv) pela página **Importar**. Eva Martins
recebe o ID `5`. Se já houver contas, confirma o ID em **Visualizar**.
Corre na raiz do projeto o seguinte pedido em PowerShell.

```powershell
$conta = Import-Csv .\user_service\test_users.csv -Encoding UTF8 | Where-Object name -eq 'Eva Martins'
$pedido = @{ user_id = '5'; password = $conta.password } | ConvertTo-Json -Compress
Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:5001/internal/authenticate' -ContentType 'application/json; charset=utf-8' -Body $pedido |
    ConvertTo-Json -Compress
```

A resposta esperada tem este conteúdo.

```json
{"user_id":"5","roles":["Exam invigilator","Professor"]}
```

## Dados dos utilizadores

O SQLite gera o identificador interno de cada conta na criação. É esse ID que
o utilizador introduz no login e que o Admin usa para identificar o aluno nas
inscrições.

O registo de um aluno pede exatamente oito algarismos (0 a 9) do número de
identificação civil no campo `civil_id`, no formulário e no CSV.
O User guarda-o como `civil_id_number` em `student_identities`, ligado ao ID
interno e com uma restrição de unicidade.
O número é texto para preservar zeros à esquerda. A validação de identidade está
prevista para quando o vigilante lê o QR do exame e introduz o número civil do
aluno. O User devolve o `student_id` para identificar o aluno no serviço de
presenças. A autenticação usa o ID interno. Na consola do User Service,
a listagem apresenta o número de Cartão de Cidadão na linha de cada aluno.

O nome e a password são obrigatórios e não podem conter apenas espaços.
As passwords são guardadas como hashes, gerados por `generate_password_hash`,
e não são apresentadas na listagem.

O modelo aceita várias disciplinas por conta. `Course.id` identifica a disciplina
no catálogo e `UserCourse` liga-a à conta. Por exemplo, a mesma Matemática A pode
estar associada às contas de Ana (`Student`) e João (`Professor`). Estas funções
exigem pelo menos uma disciplina. No formulário **Adicionar utilizador**, pesquisa e
seleciona as disciplinas do catálogo. Para criar uma disciplina, escreve o nome e
escolhe **Adicionar «nome»**. A disciplina fica no catálogo quando guardas o utilizador.
Se o seletor estiver indisponível, escreve os nomes no campo de texto e separa-os com `|`.

Os papéis disponíveis são:

- `Administrator`
- `Professor`
- `Exam invigilator`
- `Student`

No formulário, seleciona um papel ou a combinação `Professor` e `Exam invigilator`.
`Student` e `Administrator` são papéis exclusivos. O User aplica a mesma regra
no formulário e no CSV. Os nomes dos papéis no CSV têm de corresponder exatamente
aos valores acima. Papéis repetidos para o mesmo utilizador contam uma vez.
Antes de guardar, a aplicação confirma que todos os papéis selecionados existem
na base de dados. Se algum estiver em falta, apresenta uma mensagem
e não cria o utilizador nem guarda parcialmente os seus papéis. 
No CSV, a mesma situação num utilizador novo anula toda a importação.

## Importação CSV

O ficheiro deve ter extensão `.csv`, usar codificação **UTF-8** (com ou sem BOM)
e separar as colunas por vírgulas. O cabeçalho deve conter `name`, `password`
e `role`, com nomes de colunas únicos. Para alunos e professores, a coluna
`courses` deve conter pelo menos uma disciplina.
Coloca `civil_id` na última coluna sempre que o ficheiro tenha alunos e deixa
esse campo vazio nas restantes contas. O SQLite atribui o ID interno durante a
importação. O importador lê cada campo pelo nome no cabeçalho.

Separa vários papéis ou disciplinas com `|` na coluna correspondente.
Campos que contenham vírgulas devem estar entre aspas.

Exemplo:

```csv
name,password,role,courses,civil_id
Ana Silva,exemploAna123,Student,Matemática A|Física e Química A,01000001
João Pereira,exemploJoao123,Professor|Exam invigilator,Matemática A,
"Costa, Maria",exemploMaria123,Exam invigilator,,
Pedro Santos,exemploPedro123,Administrator,,
```

Para importar:

1. Guarda o exemplo num ficheiro `.csv` com codificação UTF-8.
2. Abre a página **Importar**.
3. Seleciona o ficheiro e carrega em **Importar utilizadores**.
4. Confirma a mensagem de sucesso e os quatro utilizadores na listagem.

As contas e os números civis de [test_users.csv](test_users.csv) são fictícios.
O ficheiro contém 30 alunos, 8 professores, 6 professores que também são
vigilantes, 4 vigilantes e 2 administradores. Há alunos e professores associados
a uma ou a várias disciplinas. Numa base vazia, cada conta recebe o ID da sua
posição no ficheiro, excluindo o cabeçalho. A palavra-passe de teste segue o
padrão `teste<ID>`, por exemplo `teste2` para o ID `2`. Os CSV de inscrições do
Admin usam esses IDs. Numa base que já tenha contas, consulta a listagem para
saber os IDs gerados.

A importação procura contas pelo nome e ignora uma linha quando todos os dados
coincidem. Para um aluno, confirma também se o número civil coincide com o que
foi registado nessa conta. Se a linha tentar associar um número já registado a
uma nova conta, o serviço rejeita o lote e indica a linha do conflito. Pessoas
com o mesmo nome podem ter contas distintas.

O nome e as disciplinas são comparados após remover espaços nas extremidades.
A comparação dos papéis e das disciplinas ignora a ordem e as repetições.
Para as restantes funções, `courses` pode ficar vazio ou ser omitido. A password
é verificada contra o hash guardado e deve coincidir exatamente.

Os utilizadores novos são guardados numa única transação. Dados inválidos num
utilizador novo ou erros na estrutura do CSV anulam todas as novas inserções
dessa importação. A confirmação conta apenas os utilizadores novos. Se todos
já existirem e os dados coincidirem, apresenta «A importação terminou sem novos utilizadores.»
(`count=0`).

Ficheiros sem utilizadores, cabeçalhos inválidos, linhas com um número incorreto
de campos e ficheiros com codificação inválida são rejeitados. Linhas vazias são
ignoradas. Uma segunda importação do mesmo ficheiro não adiciona utilizadores
nem altera os dados dos existentes.

## Consulta de elegibilidade (D02)

`POST /internal/users/eligibility` recebe `user_ids` (uma lista de IDs), `role`
(`Student` ou `Professor`) e `course_id`. Os IDs no JSON são textos decimais
positivos. A chamada usa `USER_PROXY_SECRET` no cabeçalho `Authorization: Bearer`.

Uma resposta `200` contém uma lista de objetos com `user_id` e `status`, pela
ordem pedida. Os estados são `eligible`, `unknown_user`, `missing_role` e
`missing_course`. Um pedido malformado devolve `400 invalid_request`.

## Lista de professores por disciplina (D05)

`GET /internal/professors?course_id=7` exige a credencial `USER_PROXY_SECRET`
no cabeçalho `Authorization: Bearer`. O pedido aceita um único parâmetro
`course_id`, em texto decimal positivo de 64 bits.

A resposta `200` contém apenas `professor_id` em texto decimal e `name`, por
ordem de nome e ID. Inclui quem acumula as funções de Professor e Vigilante.
Uma disciplina sem professores devolve `[]`. Um pedido inválido devolve
`400 invalid_request`. Uma credencial recusada devolve `403 forbidden` e a
falta de configuração devolve `503 lookup_unavailable`.

## Lista de alunos por disciplina

`GET /internal/students?course_id=7` exige a credencial do Proxy e um único
`course_id` decimal positivo de 64 bits. Devolve uma lista de IDs internos em
texto, por ordem de ID, das contas com papel `Student` associadas à disciplina.
Se não houver alunos nessa disciplina, devolve `[]`.

## Base de dados

Por omissão, o serviço utiliza o ficheiro SQLite `user_service/users.sqlite`.
O caminho é calculado a partir da localização de `us_app.py`, independentemente
da pasta a partir da qual o serviço é iniciado.
`USER_DATABASE_URL` permite configurar outra ligação SQLAlchemy, incluindo
uma base em memória para inicialização isolada durante os testes.

As tabelas inexistentes e os papéis predefinidos são criados no arranque:

| Tabela | Conteúdo |
| --- | --- |
| `users` | `id`, `name` e `password` com hash. |
| `roles` | `id` e `name`, sendo o nome único. |
| `user_roles` | Associação entre `user_id` e `role_id`, com chave primária composta. |
| `student_identities` | Associação entre `student_id` e o `civil_id_number` único, para validação de identidade. |
| `courses` | Catálogo com `id` inteiro gerado pelo SQLite e `name` único. |
| `user_courses` | Associação entre `user_id` e `course_id`, com chave primária composta. |

### Correspondência com o §2.1.1 do enunciado

O §2.1.1 descreve estes quatro campos numa tabela `Users`. O modelo SQLAlchemy
distribui os dados da conta e os papéis pelas tabelas abaixo. O relatório da
Parte 1 regista a autorização do docente para esta organização. [Enunciado da Parte 2](../refs/26-27-projecto-p2.pdf) · [Relatório da Parte 1](../docs/relatorio_parte1.md#33-modelos-sqlalchemy-e-decisão-de-modelação)

| Campo do enunciado | Campo ou relação no modelo atual |
| --- | --- |
| Nome | `User.name`, em `users.name`. |
| Identificador | `User.id`, chave primária de `users`. Na autenticação, é transportado em `user_id`. |
| Palavra-passe | `User.password`, que guarda o hash em `users.password`. |
| Papel | `User.roles` consulta `Role.name` em `roles` através de `UserRoles` (`user_roles.user_id`, `user_roles.role_id`). A combinação permitida é `Professor` com `Exam invigilator`. |

A relação entre utilizadores e papéis é de muitos para muitos, permitindo que
um utilizador tenha vários papéis e que um papel pertença a vários utilizadores.
As chaves estrangeiras são ativadas em cada ligação SQLite, impedindo associações
a utilizadores ou papéis inexistentes e a remoção direta de registos referenciados.
Ao abrir uma base anterior, o serviço cria as tabelas de disciplinas em falta e
remove a antiga coluna `users.course` quando está vazia. Se a tabela
`user_courses` tiver associações por papel, converte-as em pares únicos de
conta e disciplina.

## Testes

```powershell
.\venv\Scripts\python.exe -m unittest discover -s user_service -v
```

Os testes de criação e importação usam uma base de dados temporária.
A importação inicial do módulo usa uma base em memória, sem criar ou modificar
`user_service/users.sqlite`.
Os testes da A02 verificam a autenticação de uma conta com vários papéis, o
limite de 64 bits do ID, os pedidos inválidos e a resposta comum para palavra-passe
incorreta e conta desconhecida.
Também são verificadas as contagens da página inicial, incluindo utilizadores
com vários papéis, a preservação dos campos após erros e os redirecionamentos
de sucesso.
Os testes de importação verificam os IDs gerados, a preservação dos dados
existentes e a confirmação quando não há novos utilizadores. Conflitos nos
dados associados ao mesmo número civil rejeitam todo o lote novo.
São ainda verificadas as chaves estrangeiras e a rejeição de papéis em falta
na base de dados, incluindo o rollback de toda a importação CSV.

## Estrutura

- [us_app.py](us_app.py): configuração da aplicação, consultas, validação,
  criação de utilizadores, importação CSV, contagens do resumo e rotas.
- [user_data.py](user_data.py): modelos SQLAlchemy `User` e `Role` e a tabela
  de associação `UserRoles`.
- [templates/](templates/): páginas HTML e estrutura comum da aplicação.
- [requirements.txt](requirements.txt): dependências Python do serviço.
- [test_su_app.py](test_su_app.py): testes automatizados do serviço.
- [test_users.csv](test_users.csv) contém contas de teste para os quatro papéis,
  incluindo uma conta com vários papéis para experimentar a autenticação REST.
