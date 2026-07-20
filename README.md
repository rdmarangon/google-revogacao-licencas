# Reconciliação de licenças Google Workspace Education Plus — UFJF

Ferramenta de **reconciliação periódica** das licenças _Google Workspace for
Education Plus_ no domínio `ufjf.br`, baseada na OU (unidade organizacional) de cada
usuário no Admin Console. Roda via cron, independente do SIGA.

## Problema

O contrato parece ter **20.000** licenças _Education Plus_. Quando um usuário muda de
situação (ex.: aluno `Ativo` → `Egresso`), o SIGA move a OU dele mas **não revoga a
licença Plus**. A Plus fica "presa" em quem não deveria mais tê-la, estourando o teto
e deixando alunos ativos sem a licença.

**Solução:** reconciliação por OU (whitelist). Quem tem Plus fora das OUs autorizadas
tem a Plus revogada.

## Modelo de licenciamento (confirmado no domínio)

Todo usuário licenciado tem **Fundamentals como base** e a **Plus empilhada** por cima
(duas atribuições separadas):

| Edição                        | Product ID    | SKU ID       | Nº no domínio |
| ----------------------------- | ------------- | ------------ | ------------- |
| Education Fundamentals (base) | `Google-Apps` | `1010070001` | ~50.5k        |
| Education Plus                | `101031`      | `1010310008` | 20.000        |
| Education Plus (Staff)        | `101031`      | `1010310009` | 4.754         |

> **Segurança:** revogar a Plus só é seguro se o usuário tiver a Fundamentals como
> base (senão perde o e-mail). Hoje todos os alvos têm — mas o script **não confia
> nisso**: antes de revogar, verifica por usuário e **pula** quem não tiver
> Fundamentals. A reconciliação mexe **apenas** na SKU `1010310008`; a Fundamentals e
> a Plus (Staff) não são tocadas.
>
> **Atenção API:** no doc oficial a Fundamentals aparece sob productId `101031`, mas
> NESTE domínio ela está sob **`Google-Apps`**. Para chamadas na Fundamentals, usar
> `productId=Google-Apps`. A Plus está mesmo sob `101031`.

## Política — whitelist de OUs que PODEM ter Plus

```
/Discentes/Ativos
/Discentes/Bolsistas PU
/Docentes/Ativos
/TAEs/Ativos
/Terceirizados/Ativos
/Outros Funcionarios/Ativos
/Admins
/Emails Organizacionais        (inclui sub-OUs, ex.: /IMAP Habilitado)
/CEAD
```

Match por prefixo (inclui sub-OUs). Quem tem Plus fora dessas OUs é alvo de revogação.

### Distribuição do Plus por OU (2026-07-17) — alvos = 949

| OU                              | com Plus | ação        |
| ------------------------------- | -------: | ----------- |
| /Discentes/Ativos               |   18.297 | manter      |
| /Emails Organizacionais (+IMAP) |      705 | manter      |
| /Externos/Fora do SIGA          |      489 | **revogar** |
| /Discentes/Egressos             |      422 | **revogar** |
| /Discentes/Bolsistas PU         |       42 | manter      |
| /Discentes/Trancados            |       32 | **revogar** |
| /Outros Funcionarios/Ativos     |        3 | manter      |
| /Externos/Discentes             |        3 | **revogar** |
| /Outros Funcionarios/Inativos   |        2 | **revogar** |
| /Admins                         |        2 | manter      |
| /Terceirizados/Ativos           |        1 | manter      |
| /Docentes/Inativos              |        1 | **revogar** |
| /CEAD                           |        1 | manter      |

Total a revogar: **949** (`data/plus_a_revogar.csv`).

### Achado estrutural (para negociação contratual)

`/Discentes/Ativos` tem **27.721** pessoas, mas o teto de Plus é **20.000**. Mesmo
recuperando todos os ~949 vazamentos, **faltam licenças** para dar Plus a todos os
alunos ativos (~9.400 ficam de fora).

## Setup

### 1. Google Cloud + Service Account

- Projeto GCP: `infra-revogacao-licenca-plus`.
- Service account `sa-licencas@infra-revogacao-licenca-plus.iam.gserviceaccount.com`
  (Client ID `112516448740535903073`). Chave JSON em `secrets/` (perm 600).
- APIs habilitadas: **Admin SDK API** e **Enterprise License Manager API**.

### 2. Domain-wide delegation (Admin Console)

Segurança → Controles de API → Delegação em todo o domínio → adicionar o **Client ID**
da service account com os escopos:

```
https://www.googleapis.com/auth/admin.directory.user.readonly
https://www.googleapis.com/auth/apps.licensing
```

> `apps.licensing` não tem variante _readonly_ — cobre leitura **e** escrita
> (revogação). Não é preciso outro escopo para revogar; por isso o guardrail `--yes`.

A service account atua **em nome de** um super admin (`--admin` ou `ADMIN_EMAIL` no `.env`).

### 3. Ambiente Python

```sh
python3.12 -m venv venv
./venv/bin/python -m pip install -r requirements.txt
```

## Estrutura de pastas

```
src/     reconcile_licencas.py, list_ous.py, probe_egressos.py
secrets/ chave da service account            (gitignored)
data/    caches (users/plus) + CSVs gerados  (gitignored)
venv/    ambiente Python                     (gitignored)
```

Scripts resolvem caminhos relativos à raiz do projeto (rodam de qualquer cwd — ok p/ cron).

## Scripts

| Script                      | O que faz                                          | Escreve?               |
| --------------------------- | -------------------------------------------------- | ---------------------- |
| `src/probe_egressos.py`     | Testa auth e lista uma OU + quem tem Plus          | não                    |
| `src/list_ous.py`           | Lista todas as OUs, conta Plus por OU, gera caches | não                    |
| `src/reconcile_licencas.py` | Reconciliação por whitelist (dry-run padrão)       | só com `--apply --yes` |

### Uso

```sh
# Diagnóstico (só leitura):
./venv/bin/python src/list_ous.py --admin rodrigo.marangon@ufjf.br

# Dry-run offline (rápido, usa cache, não altera nada):
./venv/bin/python src/reconcile_licencas.py --use-cache

# Dry-run ao vivo (busca dados frescos + roda a trava de Fundamentals):
./venv/bin/python src/reconcile_licencas.py --admin rodrigo.marangon@ufjf.br

# Revogar de verdade (exige --yes; sem ele, aborta):
./venv/bin/python src/reconcile_licencas.py --admin ... --apply --yes --limit 5  # lote de teste
./venv/bin/python src/reconcile_licencas.py --admin ... --apply --yes            # todos
```

**Guardrails:** dry-run é o padrão; `--apply` sem `--yes` aborta; a trava de
Fundamentals pula quem não tem a licença-base antes de revogar.

## Segurança / arquivos que NÃO vão pro git

Ver `.gitignore`. Nunca commitar: a **chave** da service account (em `secrets/`,
contém `private_key`), o **`.env`** (admin), e os **dados** em `data/` (caches/CSVs
com PII de ~50k usuários).

## Status e histórico

### Primeiro lote aplicado (2026-07-17) — validação do fluxo de escrita

O `--apply` foi exercido num primeiro lote: **70 licenças Plus revogadas**, todas de
`/Discentes/Egressos` (lista em `data/lote1_revogados.json`). Confirmado correto — são
egressos que pela política devem perder a Plus; validou o caminho de escrita ponta a
ponta, com os usuários mantendo a Fundamentals. Os 70 slots foram repreenchidos pelo
SIGA (contagem segue em 20.000). Na prática são o 1º lote; **restam ~879** dos 949.

Depois disso foi adicionado o guardrail `--yes` e a trava de Fundamentals.

### Próximos passos

- [x] 1º lote aplicado e validado (70 egressos) → mantido.
- [ ] Validar a política com o pessoal de negócio — atenção a **Externos/Fora do SIGA**
      (489, maior fatia) e confirmar os `*/Ativos` de servidores como elegíveis.
- [ ] `--apply --yes --limit 5` de teste ao vivo, validar no Admin Console.
- [ ] `--apply --yes` completo dos alvos restantes.
- [ ] Wrapper de cron + frequência (diário parece razoável).
- [ ] (negócio) Levar ao Google o gap estrutural (27.721 ativos > 20.000 de teto).
- [ ] (futuro) Gatilho no SIGA na transição de OU, como _complemento_ da reconciliação.
