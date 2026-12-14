"""Schema do banco gestao_joga — idempotente.

Roda no boot do servidor (uma vez por processo) e pelo `init_db.py`. Pode rodar quantas vezes
quiser: cria o que falta e não mexe no que já existe.

Cuidado com DDL em produção: `ALTER TABLE` pega lock exclusivo mesmo com IF NOT EXISTS, então as
colunas novas só são adicionadas depois de conferir no catálogo que estão faltando, e tudo roda
com `lock_timeout` curto para nunca ficar preso esperando uma tabela em uso.
"""
import os

from werkzeug.security import generate_password_hash

LOCK_MIGRACAO = 7_310_001  # chave do pg_advisory_xact_lock (evita 2 processos migrando juntos)

TABELAS = [
    # ── Usuários ──────────────────────────────────────────────────────
    """
    CREATE TABLE IF NOT EXISTS usuarios (
        id                   SERIAL PRIMARY KEY,
        nome                 VARCHAR(255) NOT NULL,
        email                VARCHAR(255) UNIQUE NOT NULL,
        password_hash        VARCHAR(255) NOT NULL,
        role                 VARCHAR(20) DEFAULT 'admin',
        ativo                BOOLEAN DEFAULT true,
        must_change_password BOOLEAN DEFAULT true,
        criado_em            TIMESTAMP DEFAULT NOW()
    )""",
    "CREATE INDEX IF NOT EXISTS ix_usuarios_email ON usuarios(email)",

    # ── Categorias (centro de custo / classificação) ──────────────────
    """
    CREATE TABLE IF NOT EXISTS categorias (
        id    SERIAL PRIMARY KEY,
        nome  VARCHAR(120) NOT NULL,
        tipo  VARCHAR(10) NOT NULL CHECK (tipo IN ('receita', 'despesa')),
        cor   VARCHAR(9) DEFAULT '#38bdf8',
        ativo BOOLEAN DEFAULT true
    )""",

    # ── Contatos (clientes e fornecedores leves) ──────────────────────
    """
    CREATE TABLE IF NOT EXISTS contatos (
        id        SERIAL PRIMARY KEY,
        nome      VARCHAR(255) NOT NULL,
        tipo      VARCHAR(12) NOT NULL DEFAULT 'cliente'
                  CHECK (tipo IN ('cliente', 'fornecedor', 'ambos')),
        documento VARCHAR(20),
        email     VARCHAR(255),
        telefone  VARCHAR(30),
        ativo     BOOLEAN DEFAULT true
    )""",

    # ── Contas / Caixa (bancos e caixa) ───────────────────────────────
    """
    CREATE TABLE IF NOT EXISTS contas (
        id            SERIAL PRIMARY KEY,
        nome          VARCHAR(120) NOT NULL,
        saldo_inicial NUMERIC(14,2) DEFAULT 0,
        ativo         BOOLEAN DEFAULT true
    )""",

    # ── Lançamentos (competência: quando a receita/despesa nasce) ─────
    """
    CREATE TABLE IF NOT EXISTS lancamentos (
        id               SERIAL PRIMARY KEY,
        tipo             VARCHAR(10) NOT NULL
                         CHECK (tipo IN ('receita', 'despesa', 'imposto')),
        descricao        VARCHAR(255) NOT NULL,
        contato_id       INTEGER REFERENCES contatos(id) ON DELETE SET NULL,
        categoria_id     INTEGER REFERENCES categorias(id) ON DELETE SET NULL,
        valor_total      NUMERIC(14,2) NOT NULL,
        data_competencia DATE NOT NULL,
        num_nf           VARCHAR(60),
        nf_obs           TEXT,
        num_parcelas     INTEGER DEFAULT 1,
        criado_por       INTEGER REFERENCES usuarios(id) ON DELETE SET NULL,
        criado_em        TIMESTAMP DEFAULT NOW()
    )""",
    "CREATE INDEX IF NOT EXISTS ix_lanc_tipo ON lancamentos(tipo)",
    "CREATE INDEX IF NOT EXISTS ix_lanc_comp ON lancamentos(data_competencia)",

    # ── Parcelas (caixa: quando o dinheiro entra/sai) ─────────────────
    """
    CREATE TABLE IF NOT EXISTS parcelas (
        id               SERIAL PRIMARY KEY,
        lancamento_id    INTEGER NOT NULL REFERENCES lancamentos(id) ON DELETE CASCADE,
        numero           INTEGER NOT NULL DEFAULT 1,
        valor            NUMERIC(14,2) NOT NULL,
        data_vencimento  DATE NOT NULL,
        data_pagamento   DATE,
        conta_id         INTEGER REFERENCES contas(id) ON DELETE SET NULL,
        forma_pagamento  VARCHAR(40),
        status           VARCHAR(12) NOT NULL DEFAULT 'previsto'
                         CHECK (status IN ('previsto', 'pago', 'cancelado')),
        observacao       TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS ix_parc_lanc   ON parcelas(lancamento_id)",
    "CREATE INDEX IF NOT EXISTS ix_parc_venc   ON parcelas(data_vencimento)",
    "CREATE INDEX IF NOT EXISTS ix_parc_status ON parcelas(status)",

    # ── Parâmetros (impostos + modo da recorrência) — linha única ─────
    """
    CREATE TABLE IF NOT EXISTS parametros (
        id                 INTEGER PRIMARY KEY DEFAULT 1,
        regime             VARCHAR(20) DEFAULT 'MEI',
        das_mei_valor      NUMERIC(14,2) DEFAULT 0,
        das_vencimento_dia INTEGER DEFAULT 20,
        aliquota_simples   NUMERIC(6,3),
        CONSTRAINT parametros_single_row CHECK (id = 1)
    )""",

    # ── Contratos / Recorrências (receita ou despesa fixa mensal) ─────
    """
    CREATE TABLE IF NOT EXISTS contratos (
        id              SERIAL PRIMARY KEY,
        contato_id      INTEGER REFERENCES contatos(id) ON DELETE SET NULL,
        descricao       VARCHAR(255) NOT NULL,
        tipo            VARCHAR(10) NOT NULL CHECK (tipo IN ('receita', 'despesa')),
        categoria_id    INTEGER REFERENCES categorias(id) ON DELETE SET NULL,
        valor_mensal    NUMERIC(14,2) NOT NULL,
        dia_vencimento  INTEGER DEFAULT 10,
        data_inicio     DATE NOT NULL,
        data_fim        DATE,
        status          VARCHAR(12) DEFAULT 'ativo'
                        CHECK (status IN ('ativo', 'pausado', 'cancelado')),
        criado_por      INTEGER REFERENCES usuarios(id) ON DELETE SET NULL,
        criado_em       TIMESTAMP DEFAULT NOW()
    )""",
    "CREATE INDEX IF NOT EXISTS ix_contratos_status ON contratos(status)",

    # Meses em que o contrato NÃO deve gerar cobrança (o lançamento gerado foi excluído de propósito)
    """
    CREATE TABLE IF NOT EXISTS contrato_pulos (
        contrato_id INTEGER NOT NULL REFERENCES contratos(id) ON DELETE CASCADE,
        mes         DATE NOT NULL,
        criado_em   TIMESTAMP DEFAULT NOW(),
        PRIMARY KEY (contrato_id, mes)
    )""",

    # ── Transferências entre contas (não é receita nem despesa) ───────
    """
    CREATE TABLE IF NOT EXISTS transferencias (
        id            SERIAL PRIMARY KEY,
        conta_origem  INTEGER NOT NULL REFERENCES contas(id),
        conta_destino INTEGER NOT NULL REFERENCES contas(id),
        valor         NUMERIC(14,2) NOT NULL CHECK (valor > 0),
        data          DATE NOT NULL,
        descricao     VARCHAR(255),
        criado_por    INTEGER REFERENCES usuarios(id) ON DELETE SET NULL,
        criado_em     TIMESTAMP DEFAULT NOW(),
        CHECK (conta_origem <> conta_destino)
    )""",

    # ── Orçamentos gerados pelo Agente Comercial (histórico) ──────────
    """
    CREATE TABLE IF NOT EXISTS orcamentos (
        id           SERIAL PRIMARY KEY,
        criado_por   INTEGER REFERENCES usuarios(id) ON DELETE SET NULL,
        tipo_servico VARCHAR(30),
        payload      JSONB,
        criado_em    TIMESTAMP DEFAULT NOW()
    )""",

    # ── Histórico de alterações (quem excluiu/estornou/editou o quê) ──
    """
    CREATE TABLE IF NOT EXISTS historico (
        id          SERIAL PRIMARY KEY,
        usuario_id  INTEGER REFERENCES usuarios(id) ON DELETE SET NULL,
        acao        VARCHAR(40) NOT NULL,
        entidade    VARCHAR(40) NOT NULL,
        entidade_id INTEGER,
        detalhe     JSONB,
        criado_em   TIMESTAMP DEFAULT NOW()
    )""",

    # ── Prospecção: empresas-alvo (base da Receita) + funil comercial ──
    # Uma linha por empresa (raiz do CNPJ). Os campos "da Receita" são reescritos a cada importação
    # mensal; os campos do funil/qualificação são nossos e nunca são tocados pela importação.
    """
    CREATE TABLE IF NOT EXISTS prospects (
        id               SERIAL PRIMARY KEY,
        cnpj_basico      VARCHAR(8) UNIQUE NOT NULL,
        cnpj             VARCHAR(14),
        razao_social     VARCHAR(255),
        nome_fantasia    VARCHAR(255),
        setor            VARCHAR(40),
        cnae             VARCHAR(7),
        cnae_descricao   VARCHAR(255),
        municipio        VARCHAR(80),
        municipios_es    TEXT,
        bairro           VARCHAR(120),
        endereco         VARCHAR(400),
        cep              VARCHAR(8),
        telefone1        VARCHAR(30),
        telefone2        VARCHAR(30),
        email            VARCHAR(255),
        porte            VARCHAR(20),
        simples          BOOLEAN,
        capital_social   NUMERIC(16,2),
        estab_brasil     INTEGER,
        estab_es         INTEGER,
        uf_matriz        VARCHAR(2),
        atacado_sec      BOOLEAN,
        abertura         DATE,
        nota             INTEGER,
        faixa            CHAR(1),
        base_mes         VARCHAR(7),
        novo_em          VARCHAR(7),
        ativo_receita    BOOLEAN DEFAULT true,
        lat              DOUBLE PRECISION,
        lng              DOUBLE PRECISION,
        geo_precisao     VARCHAR(12),
        geo_em           TIMESTAMP,
        status           VARCHAR(20) NOT NULL DEFAULT 'novo' CHECK (status IN
                         ('novo','contatado','visita_marcada','visitado','proposta','cliente','descartado')),
        status_em        TIMESTAMP,
        motivo_descarte  VARCHAR(255),
        proximo_em       DATE,
        proximo_passo    VARCHAR(255),
        contato_nome     VARCHAR(120),
        contato_cargo    VARCHAR(80),
        contato_telefone VARCHAR(30),
        contato_email    VARCHAR(255),
        erp              VARCHAR(60),
        qtd_vendedores   INTEGER,
        qtd_skus         INTEGER,
        dor              TEXT,
        observacoes      TEXT,
        ultimo_contato_em TIMESTAMP,
        cliente_em       DATE,
        contato_id       INTEGER REFERENCES contatos(id) ON DELETE SET NULL,
        criado_em        TIMESTAMP DEFAULT NOW(),
        atualizado_em    TIMESTAMP DEFAULT NOW()
    )""",
    "CREATE INDEX IF NOT EXISTS ix_pros_faixa ON prospects(faixa)",
    "CREATE INDEX IF NOT EXISTS ix_pros_status ON prospects(status)",
    "CREATE INDEX IF NOT EXISTS ix_pros_municipio ON prospects(municipio)",
    "CREATE INDEX IF NOT EXISTS ix_pros_proximo ON prospects(proximo_em)",
    "CREATE INDEX IF NOT EXISTS ix_pros_geo ON prospects(lat, lng)",

    # Histórico de contatos com a empresa (ligação, WhatsApp, e-mail, visita/check-in, nota)
    """
    CREATE TABLE IF NOT EXISTS prospect_interacoes (
        id          SERIAL PRIMARY KEY,
        prospect_id INTEGER NOT NULL REFERENCES prospects(id) ON DELETE CASCADE,
        usuario_id  INTEGER REFERENCES usuarios(id) ON DELETE SET NULL,
        tipo        VARCHAR(12) NOT NULL CHECK (tipo IN ('ligacao','whatsapp','email','visita','nota')),
        resultado   VARCHAR(40),
        nota        TEXT,
        lat         DOUBLE PRECISION,
        lng         DOUBLE PRECISION,
        client_uuid VARCHAR(40) UNIQUE,
        criado_em   TIMESTAMP DEFAULT NOW()
    )""",
    "CREATE INDEX IF NOT EXISTS ix_pint_prospect ON prospect_interacoes(prospect_id, criado_em DESC)",
    "CREATE INDEX IF NOT EXISTS ix_pint_criado ON prospect_interacoes(criado_em)",

    # Rota de visitas: paradas de um usuário num dia, na ordem combinada
    """
    CREATE TABLE IF NOT EXISTS rota_paradas (
        id          SERIAL PRIMARY KEY,
        usuario_id  INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
        data        DATE NOT NULL,
        prospect_id INTEGER NOT NULL REFERENCES prospects(id) ON DELETE CASCADE,
        ordem       INTEGER NOT NULL DEFAULT 0,
        eta_min     INTEGER,
        visitado_em TIMESTAMP,
        criado_em   TIMESTAMP DEFAULT NOW(),
        UNIQUE (usuario_id, data, prospect_id)
    )""",
    "CREATE INDEX IF NOT EXISTS ix_rota_dia ON rota_paradas(usuario_id, data, ordem)",

    # Consumo de geocodificação do Google por mês (teto em parametros.pros_geocode_limite)
    """
    CREATE TABLE IF NOT EXISTS geocode_uso (
        mes VARCHAR(7) PRIMARY KEY,
        qtd INTEGER NOT NULL DEFAULT 0
    )""",
]

# (tabela, coluna, definição) — só roda o ALTER se a coluna não existir
COLUNAS = [
    # Liga o lançamento gerado ao contrato de origem (rastreio, dedup e MRR)
    ('lancamentos', 'contrato_id', 'INTEGER REFERENCES contratos(id) ON DELETE SET NULL'),
    # Baixa com valor diferente do previsto (juros/desconto). NULL = pagou exatamente o valor.
    ('parcelas', 'valor_pago', 'NUMERIC(14,2)'),
    # Recorrência: 'manual' (botão) ou 'automatico' (gera sozinho todo mês)
    ('parametros', 'recorrencia_modo', "VARCHAR(12) DEFAULT 'manual'"),
    ('parametros', 'recorrencia_auto_desde', 'DATE'),
    # Simples Nacional: base do DAS por competência (padrão) ou por caixa
    ('parametros', 'simples_base', "VARCHAR(12) DEFAULT 'competencia'"),
    # Prospecção: mensagem do WhatsApp, ponto de partida das rotas, tempo de visita, teto do Google
    ('parametros', 'pros_msg_whatsapp', 'TEXT'),
    ('parametros', 'pros_origem_nome', 'VARCHAR(200)'),
    ('parametros', 'pros_origem_lat', 'DOUBLE PRECISION'),
    ('parametros', 'pros_origem_lng', 'DOUBLE PRECISION'),
    ('parametros', 'pros_visita_min', 'INTEGER DEFAULT 40'),
    ('parametros', 'pros_inicio', "VARCHAR(5) DEFAULT '08:30'"),
    ('parametros', 'pros_geocode_limite', 'INTEGER DEFAULT 5000'),
]

INDICES_POS = [
    "CREATE INDEX IF NOT EXISTS ix_lanc_contrato ON lancamentos(contrato_id)",
    "CREATE INDEX IF NOT EXISTS ix_parc_conta ON parcelas(conta_id)",
]

USUARIOS_SEED = [
    ('Gabriel', 'ggabriel.milho@gmail.com'),
    ('João',    'jjvictorep@gmail.com'),
]

CATEGORIAS_SEED = [
    ('Serviços / Projetos', 'receita', '#34d399'),
    ('Automação / IA',      'receita', '#38bdf8'),
    ('Consultoria',         'receita', '#818cf8'),
    ('Outras receitas',     'receita', '#a3e635'),
    ('Infra / Cloud',       'despesa', '#f87171'),
    ('Salários / Pró-labore', 'despesa', '#fb923c'),
    ('Ferramentas / SaaS',  'despesa', '#fbbf24'),
    ('Marketing',           'despesa', '#f472b6'),
    ('Impostos',            'despesa', '#94a3b8'),
    ('Outras despesas',     'despesa', '#64748b'),
]


def _coluna_existe(cur, tabela, coluna):
    cur.execute("""
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = current_schema() AND table_name = %s AND column_name = %s
    """, (tabela, coluna))
    return cur.fetchone() is not None


def migrar(conn, log=print):
    """Cria/atualiza o schema e os seeds. Não faz commit — quem chama decide."""
    cur = conn.cursor()
    cur.execute("SET LOCAL lock_timeout = '5s'")
    cur.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK_MIGRACAO,))

    for sql in TABELAS:
        cur.execute(sql)
    for tabela, coluna, definicao in COLUNAS:
        if not _coluna_existe(cur, tabela, coluna):
            cur.execute(f"ALTER TABLE {tabela} ADD COLUMN {coluna} {definicao}")
            log(f"[migração] coluna {tabela}.{coluna} criada")
    for sql in INDICES_POS:
        cur.execute(sql)

    # ── Seeds ─────────────────────────────────────────────────────────
    cur.execute("INSERT INTO parametros (id) VALUES (1) ON CONFLICT (id) DO NOTHING")

    senha_inicial = os.getenv('SEED_SENHA_INICIAL', 'joga123')
    for nome, email in USUARIOS_SEED:
        cur.execute("SELECT id FROM usuarios WHERE email = %s", (email,))
        if not cur.fetchone():
            cur.execute(
                """INSERT INTO usuarios (nome, email, password_hash, role, must_change_password)
                   VALUES (%s, %s, %s, 'admin', true)""",
                (nome, email, generate_password_hash(senha_inicial))
            )
            log(f"[seed] usuário criado: {email} (troca de senha obrigatória no 1º acesso)")

    cur.execute("SELECT COUNT(*) FROM categorias")
    if cur.fetchone()[0] == 0:
        cur.executemany("INSERT INTO categorias (nome, tipo, cor) VALUES (%s, %s, %s)", CATEGORIAS_SEED)
        log(f"[seed] {len(CATEGORIAS_SEED)} categorias default criadas")

    cur.execute("SELECT COUNT(*) FROM contas")
    if cur.fetchone()[0] == 0:
        cur.execute("INSERT INTO contas (nome, saldo_inicial) VALUES ('Caixa', 0)")
        log("[seed] conta 'Caixa' criada")

    # ── Prospecção: supermercados em setor próprio (vale para bases já importadas) ──
    from prospeccao_core import SQL_SETOR_SUPERMERCADO
    cur.execute(SQL_SETOR_SUPERMERCADO)
    if cur.rowcount:
        log(f"[migração] {cur.rowcount} empresa(s) movida(s) para o setor Supermercados")

    # ── Correção de dados: toda baixa precisa de conta ────────────────
    # Antes a baixa aceitava "sem conta" e o valor entrava no saldo do Dashboard mas em nenhuma
    # conta. Essas baixas antigas passam para a primeira conta ativa (normalmente "Caixa").
    cur.execute("""
        UPDATE parcelas SET conta_id = (SELECT id FROM contas WHERE ativo ORDER BY id LIMIT 1)
        WHERE status = 'pago' AND conta_id IS NULL
          AND EXISTS (SELECT 1 FROM contas WHERE ativo)
    """)
    if cur.rowcount:
        log(f"[migração] {cur.rowcount} baixa(s) sem conta atribuída(s) à conta padrão")

    cur.close()
