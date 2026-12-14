# Gestão JOGA — Sistema Financeiro

Controle financeiro da **JOGA Soluções Empresariais**: Receitas, Despesas, Impostos e Caixa,
com parcelamento (contas a pagar/receber), registro de NF e fluxo de caixa projetado.

Mesma stack e padrão de deploy do app Multpel (Flask + Docker Swarm + Traefik + GHCR).

---

## 🛠 Stack

| Camada | Tecnologia |
|---|---|
| Backend | Flask 3 + Waitress (WSGI prod) |
| Frontend | HTML + CSS + JS puro (sem build step) + Chart.js (CDN) |
| Banco | PostgreSQL |
| Auth | Sessão Flask + hash Werkzeug (troca de senha no 1º acesso) |
| Deploy | Docker Swarm + Traefik (TLS Let's Encrypt) + Portainer |
| Registry | GitHub Container Registry (GHCR) |
| CI/CD | GitHub Actions (build + push em push pra `main`) |

- **URL produção**: https://gestao.jogasolucoes.com.br
- **Imagem**: `ghcr.io/jogasolucoesempresarias-debug/gestaojoga:latest`

---

## 📁 Estrutura

```
GestaoJoga/
├── server.py                 # Backend Flask (auth + módulo financeiro)
├── schema.py                 # Schema idempotente + seeds (roda sozinho no boot do servidor)
├── init_db.py                # Roda o schema.py à mão (ambiente novo)
├── tests/                    # pytest — banco próprio gestao_joga_test (roda no CI antes do build)
├── _create_db.py             # Cria o database local (quando psql não está no PATH)
├── _smoke.py                 # Smoke test end-to-end da API (não deixa resíduo)
├── requirements.txt
├── Dockerfile
├── docker-compose.prod.yml   # Stack Swarm + Traefik labels
├── docker-compose.dev.yml    # Postgres local em container (opcional)
├── .env.example
├── .github/workflows/deploy.yml
├── prospeccao.py / prospeccao_core.py / prospeccao.html  # painel de visitas (Prospecção)
├── static/  (app.css, app.js)
├── login.html / trocar-senha.html
├── index.html (dashboard) / lancamentos.html / contas.html
├── impostos.html / cadastros.html
```

---

## 🧠 Modelo de dados

Separa **competência** (quando a receita/despesa nasce) de **caixa/vencimento**
(quando o dinheiro entra/sai). Um lançamento parcelado vira **1 header + N parcelas**.

- `usuarios` — login (Gabriel + João)
- `categorias` — classificação/centro de custo (receita | despesa)
- `contatos` — clientes e fornecedores
- `contas` — caixa e bancos (saldo inicial + movimentos)
- `lancamentos` — competência (tipo, valor, NF, categoria, contato)
- `parcelas` — caixa (vencimento, status previsto/pago/cancelado; `atrasado` é derivado)
- `parametros` — regime (MEI = DAS fixo; Simples = alíquota efetiva × faturamento do mês), modo da recorrência
- `contratos` — recorrências (MRR); `contrato_pulos` = meses que não devem gerar cobrança
- `transferencias` — dinheiro movido entre contas (não é receita nem despesa)
- `historico` — quem editou/excluiu/estornou o quê (com o "antes" em JSON)

**Cálculos** (derivados em query, sem cron):
- Saldo atual = Σ contas ativas (saldo inicial ± baixas pelo valor pago ± transferências)
- A receber/pagar (30/60/90d) = parcelas previstas + cobranças de contratos ainda não geradas
- Fluxo projetado = entradas − saídas previstas por mês, acumulado a partir do saldo
- Recorrência: modo **manual** (botão) ou **automático** (gera o mês na 1ª requisição do dia,
  desde o mês em que o modo foi ligado). Excluir um lançamento gerado marca o mês como pulado.

---

## ⌖ Prospecção (painel de visitas do comercial)

Tela `/prospeccao`, feita para o celular (abas embaixo): **Hoje** (retornos que vencem, rota do dia),
**Lista** (filtros, busca, "perto de mim", exportar telefones), **Mapa**, **Rota** (melhor ordem, Google Maps,
Waze, check-in "Cheguei") e **Números** (atividade por semana, conversão por faixa/setor, ERPs, descartes).
Cada empresa tem ficha com Ligar/WhatsApp/E-mail, funil (`novo → contatado → visita marcada → visitado →
proposta → cliente | descartado`), registro de contatos com retorno agendado e qualificação (quem decide, ERP,
vendedores, SKUs, dor). Virar **cliente** cria o contato em Cadastros.

- **Base:** vem da Receita (dados abertos do CNPJ) pelo projeto `JOGA-Prospeccao/` (fora deste repo):
  `exportar_gestao.py` gera `prospects_es_AAAA-MM.csv.gz`, importado na tela (⚙ Base). A importação mensal
  atualiza os dados da Receita e **nunca** mexe no funil/qualificação; quem saiu da base fica marcado.
  O arquivo tem telefone e e-mail das empresas: **nunca** commitar (este repo é público).
- **Localização:** Google Geocoding, em lote por faixa (⚙ Base) e na hora para paradas da rota; teto mensal
  configurável (`geocode_uso`). Endereço que muda na importação perde a coordenada (exceto corrigida à mão).
- **Rota:** 1 chamada à matriz de tempo do openrouteservice (`/v2/matrix/driving-car`; o `/optimization` não
  existe no host novo api.heigit.org) e a ordem é calculada aqui (vizinho mais próximo + 2-opt). Sem ORS, usa
  linha reta × 1,3. O link do Google Maps vai em trechos de até 10 paradas.
- **Sem sinal:** registros feitos sem internet ficam no celular (`localStorage`) e são reenviados; o
  `client_uuid` impede duplicar.
- Código: `prospeccao.py` (API), `prospeccao_core.py` (regras puras), `prospeccao.html` (tela),
  testes em `tests/test_prospeccao.py`.

---

## 🔧 Setup local (dev)

```powershell
# 1. venv + deps
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# 2. .env (copie de .env.example e ajuste DB_PASSWORD)
#    DB_HOST=localhost  DB_NAME=gestao_joga

# 3. criar database + tabelas + seed
.\.venv\Scripts\python.exe -X utf8 _create_db.py   # cria o database (dispensa psql)
.\.venv\Scripts\python.exe -X utf8 init_db.py      # cria tabelas + usuários + categorias

# 4. subir servidor (DEV=1 usa o reloader do Flask; sem isso usa Waitress)
$env:DEV="1"; .\.venv\Scripts\python.exe -X utf8 server.py
```

Acesse http://localhost:5000 → login `ggabriel.milho@gmail.com` / `joga123`
(troca de senha obrigatória no 1º acesso).

Testes (criam e usam o banco `gestao_joga_test`, nunca o de dev):
```powershell
.\.venv\Scripts\python.exe -X utf8 -m pytest tests -q
```

---

## 🚀 Deploy produção

Fluxo: `git push main` → GitHub Actions roda os testes, builda e publica a imagem no GHCR →
no servidor, Portainer/Swarm faz `pull` + `service update`. Ao subir, o servidor migra o banco
sozinho (cria tabela/coluna que falta, com `lock_timeout` curto) — não precisa rodar `init_db.py`.

### Primeira vez
1. **PostgreSQL**: criar database `gestao_joga` no Postgres compartilhado do Swarm
2. **DNS Cloudflare**: registro `gestao.jogasolucoes.com.br` → IP do servidor
3. **Portainer**: criar stack com `docker-compose.prod.yml` e preencher as env vars
   (`SECRET_KEY`, `DB_USER`, `DB_PASSWORD` — idealmente como secrets)
4. **Inicializar tabelas** dentro do container:
   ```bash
   docker exec $(docker ps -q -f name=gestaojoga) python -X utf8 init_db.py
   ```

### Updates futuros
```bash
docker pull ghcr.io/jogasolucoesempresarias-debug/gestaojoga:latest
docker service update --image ghcr.io/jogasolucoesempresarias-debug/gestaojoga:latest --force gestaojoga_gestaojoga-app
```

---

## 🔐 Ambiente (`.env`)

Mesmos **nomes** em todo lugar; o que muda são os **valores** por ambiente. O código só lê
`os.getenv(...)` — nunca sabe se é local ou prod.

| Variável | Local | Produção (Portainer) |
|---|---|---|
| `DB_HOST` | `localhost` | `postgres_postgres` |
| `DB_PASSWORD` | senha local | **secret** |
| `SECRET_KEY` | qualquer | **secret** (`secrets.token_hex(32)`) |
| `GOOGLE_MAPS_API_KEY` | chave do Maps | mesma chave (Prospecção: localizar endereços) |
| `ORS_API_KEY` | chave do openrouteservice | mesma chave (Prospecção: tempo de estrada da rota) |

O `.env` **nunca** é commitado (só o `.env.example`).
