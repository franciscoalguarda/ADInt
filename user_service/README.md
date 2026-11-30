# User Service

Aplicação Flask para gerir os utilizadores do sistema de correção de exames.
Implementa as funcionalidades da primeira parte do projeto:

- **SU_1:** listar os utilizadores e os respetivos papéis.
- **SU_2:** adicionar um utilizador através de um formulário.
- **SU_3:** importar vários utilizadores através de um ficheiro CSV.

Um utilizador pode ter vários papéis. As páginas de gestão da Parte 1 ainda são
acessíveis sem autenticação. Na Parte 2, a A02 disponibiliza a validação REST
das credenciais para o Proxy.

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
.\venv\Scripts\python.exe user_service\su_app.py
```

Abre [http://127.0.0.1:5001](http://127.0.0.1:5001) no navegador.
O serviço é iniciado em modo de desenvolvimento, com `debug=True`.

## Páginas

| Caminho | Métodos | Funcionalidade |
| --- | --- | --- |
| `/` | GET | Página inicial com cartões de ação, total de utilizadores e contagens por papel. |
| `/list_users` | GET | SU_1: listar identificadores, nomes, disciplinas e papéis, por ordem de identificador. |
| `/list_users/sucess` | GET | Listar utilizadores com a confirmação de adição ou importação. |
| `/users/add` | GET, POST | SU_2: apresentar o formulário e adicionar um utilizador. |
| `/users/bulk-add` | GET, POST | SU_3: apresentar o formulário e importar um CSV. |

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

Para experimentar, inicia o serviço, importa [test_users.csv](test_users.csv)
numa base de teste pela página **Bulk Add Users** e corre na raiz do projeto o
seguinte pedido em PowerShell.

```powershell
$conta = Import-Csv .\user_service\test_users.csv -Encoding UTF8 | Where-Object id -eq '1005'
$pedido = @{ user_id = $conta.id; password = $conta.password } | ConvertTo-Json -Compress
Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:5001/internal/authenticate' -ContentType 'application/json; charset=utf-8' -Body $pedido |
    ConvertTo-Json -Compress
```

A resposta esperada tem este conteúdo.

```json
{"user_id":"1005","roles":["Administrator","Professor"]}
```

## Dados dos utilizadores

O identificador é introduzido no formulário ou fornecido no CSV. A aplicação
valida que é um inteiro positivo, único e não superior a `2**63 - 1`.

O nome e a password são obrigatórios e não podem conter apenas espaços.
As passwords são guardadas como hashes, gerados por `generate_password_hash`,
e não são apresentadas na listagem.

O modelo aceita várias disciplinas por conta. `Course.id` identifica a disciplina
no catálogo e `UserCourse` liga-a à conta. Por exemplo, a mesma Matemática A pode
estar associada às contas de Ana (`Student`) e João (`Professor`). No formulário,
indica as disciplinas no campo **Courses** e separa os nomes com `|`.

Os papéis disponíveis são:

- `Administrator`
- `Professor`
- `Exam invigilator`
- `Student`

No formulário de criação, seleciona um ou mais papéis através das checkboxes.
Os nomes dos papéis no CSV têm de corresponder exatamente aos valores acima.
Papéis repetidos para o mesmo utilizador são considerados apenas uma vez.
Antes de guardar, a aplicação confirma que todos os papéis selecionados existem
na base de dados. Se algum estiver em falta, apresenta uma mensagem
e não cria o utilizador nem guarda parcialmente os seus papéis. 
No CSV, a mesma situação num utilizador novo anula toda a importação.

## Importação CSV

O ficheiro deve ter extensão `.csv`, usar codificação **UTF-8** (com ou sem BOM)
e separar as colunas por vírgulas. O cabeçalho deve conter as colunas
`id`, `name`, `password` e `role`, sem nomes de colunas repetidos. A coluna
`courses` é opcional. Quando está no cabeçalho, cada linha inclui o campo e pode
deixá-lo vazio. As colunas de disciplinas dos formatos anteriores são lidas como
um único conjunto.

Separa vários papéis ou disciplinas com `|` na coluna correspondente.
Campos que contenham vírgulas devem estar entre aspas.

Exemplo:

```csv
id,name,password,role,courses
1001,Ana Silva,exemploAna123,Student,Matemática A|Física e Química A
2001,João Pereira,exemploJoao123,Professor|Exam invigilator,Matemática A
3001,"Costa, Maria",exemploMaria123,Exam invigilator,
4001,Pedro Santos,exemploPedro123,Administrator,
```

Para importar:

1. Guarda o exemplo num ficheiro `.csv` com codificação UTF-8.
2. Abre a página **Bulk Add Users**.
3. Seleciona o ficheiro e carrega em **Import Users**.
4. Confirma a mensagem de sucesso e os quatro utilizadores na listagem.

Para importar os quatro utilizadores do exemplo, os seus identificadores devem
estar livres na base de dados.

A importação ignora utilizadores já existentes quando coincidem o nome, a
password, os papéis e as disciplinas fornecidas. Se algum dado diferir,
todo o novo CSV é rejeitado: a mensagem identifica o ID e a linha do conflito,
sem apresentar passwords. Os utilizadores existentes mantêm todos os seus dados.
O nome é comparado após remover espaços nas extremidades; os papéis são
comparados sem considerar a ordem ou repetições; a password é verificada contra
o hash guardado e deve coincidir exatamente.

Um campo de disciplinas vazio declara que a conta tem zero disciplinas. Se o
cabeçalho omitir o campo, a comparação usa o nome, a password e os papéis.
Os nomes das disciplinas são comparados depois de remover espaços nas
extremidades. A ordem dos nomes e as repetições são ignoradas.

Para utilizadores que já existiam antes da importação, todas as ocorrências do
ID são comparadas com os dados guardados. Uma linha correta não esconde um
conflito numa ocorrência posterior. Para IDs novos repetidos no mesmo ficheiro,
considera apenas a primeira ocorrência, mesmo que as seguintes tenham dados
diferentes. Os IDs são comparados como inteiros: `1001` e `01001` identificam o
mesmo utilizador.

Os utilizadores novos são guardados numa única transação. Dados inválidos num
utilizador novo anulam todas as novas inserções dessa importação. Erros na
estrutura do CSV ou nos identificadores também rejeitam o lote inteiro.
A confirmação conta apenas os utilizadores novos. Se todos já existirem e os dados coincidirem,
apresenta `No new users were imported.` (`count=0`). A criação individual pelo
formulário continua a rejeitar identificadores já existentes.

Ficheiros sem utilizadores, cabeçalhos inválidos, linhas com um número incorreto
de campos e ficheiros com codificação inválida são rejeitados. Linhas vazias são
ignoradas. Uma segunda importação do mesmo ficheiro não adiciona utilizadores
nem altera os dados dos existentes.

## Base de dados

Por omissão, o serviço utiliza o ficheiro SQLite `user_service/users.sqlite`.
O caminho é calculado a partir da localização de `su_app.py`, independentemente
da pasta a partir da qual o serviço é iniciado.
`USER_DATABASE_URL` permite configurar outra ligação SQLAlchemy, incluindo
uma base em memória para inicialização isolada durante os testes.

As tabelas inexistentes e os papéis predefinidos são criados no arranque:

| Tabela | Conteúdo |
| --- | --- |
| `users` | `id`, `name` e `password` com hash. |
| `roles` | `id` e `name`, sendo o nome único. |
| `user_roles` | Associação entre `user_id` e `role_id`, com chave primária composta. |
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
| Papel | `User.roles` consulta `Role.name` em `roles` através de `UserRoles` (`user_roles.user_id`, `user_roles.role_id`). Uma conta pode ter vários papéis. |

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
Os testes de importação verificam também a exclusão de IDs duplicados, a
preservação dos dados existentes, a primeira ocorrência no CSV e a confirmação
quando não há novos utilizadores. Conflitos de nome, papéis ou password com um
CSV anterior rejeitam todo o lote novo e preservam os registos originais.
São ainda verificadas as chaves estrangeiras e a rejeição de papéis em falta
na base de dados, incluindo o rollback de toda a importação CSV.

## Estrutura

- [su_app.py](su_app.py): configuração da aplicação, consultas, validação,
  criação de utilizadores, importação CSV, contagens do resumo e rotas.
- [user_data.py](user_data.py): modelos SQLAlchemy `User` e `Role` e a tabela
  de associação `UserRoles`.
- [templates/](templates/): páginas HTML e estrutura comum da aplicação.
- [requirements.txt](requirements.txt): dependências Python do serviço.
- [test_su_app.py](test_su_app.py): testes automatizados do serviço.
- [test_users.csv](test_users.csv) contém contas de teste para os quatro papéis,
  incluindo uma conta com vários papéis para experimentar a autenticação REST.
