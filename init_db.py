"""
Script de inicialização do banco de dados.

Funções disponíveis:
- run_migrations(): Cria/atualiza todas as tabelas (CREATE TABLE IF NOT EXISTS + ALTER TABLE incrementais).
- create_admin_user(): Garante que o usuário admin padrão exista.
- dedup_nfe_vinculo(): Remove duplicatas de nfe_produto_vinculo (execute só quando necessário, nunca no boot).

Como usar via CLI:
    python init_db.py              # roda run_migrations() + create_admin_user()
    python init_db.py --dedup      # também executa dedup_nfe_vinculo()
"""
import sys
import mysql.connector
from config import Config
from utils.db_helper import execute_query, get_last_db_error
from utils.auth_helper import hash_password

# Advisory lock que serializa as migrations entre os workers do gunicorn.
_MIGRATION_LOCK = 'qualicontax_migrations'
_MIGRATION_LOCK_TIMEOUT = 120  # segundos que um worker espera pelo lock


def _migrate(sql, fetch=False):
    """Executa um DDL de migration de forma FATAL.

    Ao contrário do ``execute_query`` (que loga o erro e devolve ``None`` para o
    resto do app seguir), aqui uma falha de ``CREATE``/``ALTER`` levanta
    ``RuntimeError`` com a query e o erro real do banco — abortando o boot em vez
    de subir um deploy "com sucesso" e schema incompleto (o que aconteceu na
    Fase 1). O parâmetro ``fetch`` é aceito só por compatibilidade com o formato
    das chamadas existentes; migration é sempre DDL não-fetch.
    """
    if execute_query(sql, fetch=False) is None:
        erro = get_last_db_error() or 'sem detalhe do driver (falha de conexão?)'
        primeira = next((ln.strip() for ln in sql.splitlines() if ln.strip()), sql.strip())
        raise RuntimeError(f'Migration abortada — {erro} | DDL: {primeira[:180]}')


def run_migrations():
    """Serializa as migrations entre os workers via advisory lock do MySQL.

    Sem ``--preload``, cada um dos 4 workers do gunicorn chama isto no boot
    (``MIGRATIONS_DONE`` é env por-processo). O ``GET_LOCK`` garante que só UM roda
    o DDL por vez — os outros esperam a liberação e seguem (o corpo é idempotente,
    então a 2ª passagem é no-op rápido). Isso mata a corrida de CREATE/ALTER
    simultâneos que gerava contenção de metadata lock no boot.

    O lock vive numa conexão DEDICADA (``GET_LOCK`` é por sessão; não pode usar o
    pool, cujas conexões giram entre chamadas). Se o lock não vier no timeout,
    outro worker está migrando — seguimos sem reexecutar.
    """
    conn = None
    got_lock = False
    try:
        conn = mysql.connector.connect(
            host=Config.DB_HOST, port=Config.DB_PORT, database=Config.DB_NAME,
            user=Config.DB_USER, password=Config.DB_PASSWORD,
            connection_timeout=Config.DB_CONNECT_TIMEOUT, autocommit=True,
            time_zone='-03:00',  # Brasília (UTC-3), consistente com o pool
        )
        cur = conn.cursor()
        cur.execute("SELECT GET_LOCK(%s, %s)", (_MIGRATION_LOCK, _MIGRATION_LOCK_TIMEOUT))
        got_lock = (cur.fetchone() or [0])[0] == 1
        cur.close()
        if not got_lock:
            print(f"⚠ Migrations: lock '{_MIGRATION_LOCK}' não obtido em "
                  f"{_MIGRATION_LOCK_TIMEOUT}s — outro worker está migrando. Seguindo.")
            return
        _apply_migrations()
    finally:
        if conn is not None:
            try:
                if got_lock:
                    _c = conn.cursor()
                    _c.execute("SELECT RELEASE_LOCK(%s)", (_MIGRATION_LOCK,))
                    _c.fetchall()
                    _c.close()
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass


def _apply_migrations():
    """
    Cria ou atualiza todas as tabelas do banco de dados.
    Usa CREATE TABLE IF NOT EXISTS + ALTER TABLE incremental para ser idempotente.
    Seguro executar múltiplas vezes.
    """

    # ---- Tabela principal de Usuários ----
    _migrate("""
        CREATE TABLE IF NOT EXISTS usuarios (
            id INT AUTO_INCREMENT PRIMARY KEY,
            nome VARCHAR(255) NOT NULL,
            email VARCHAR(255) NOT NULL UNIQUE,
            senha_hash VARCHAR(512) NOT NULL,
            tipo_usuario ENUM('ADMIN','GERENTE','CONTADOR','ASSISTENTE','ESTAGIARIO') NOT NULL DEFAULT 'ASSISTENTE',
            situacao ENUM('ATIVO','INATIVO') NOT NULL DEFAULT 'ATIVO',
            cpf VARCHAR(14) NULL,
            telefone VARCHAR(20) NULL,
            departamento_id INT NULL,
            cargo VARCHAR(100) NULL,
            capacidade_tarefas INT NOT NULL DEFAULT 10,
            data_admissao DATE NULL,
            foto_perfil VARCHAR(500) NULL,
            criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            atualizado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            INDEX idx_email (email),
            INDEX idx_tipo (tipo_usuario),
            INDEX idx_situacao (situacao)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    # Incremental: garante colunas que podem estar ausentes em DBs mais antigos.
    for _col_name, _col_def in [
        ('cpf',               'VARCHAR(14) NULL'),
        ('telefone',          'VARCHAR(20) NULL'),
        ('departamento_id',   'INT NULL'),
        ('cargo',             'VARCHAR(100) NULL'),
        ('capacidade_tarefas','INT NOT NULL DEFAULT 10'),
        ('data_admissao',     'DATE NULL'),
        ('foto_perfil',       'VARCHAR(500) NULL'),
        ('tipo_usuario',      "ENUM('ADMIN','GERENTE','CONTADOR','ASSISTENTE','ESTAGIARIO') NOT NULL DEFAULT 'ASSISTENTE'"),
        ('situacao',          "ENUM('ATIVO','INATIVO') NOT NULL DEFAULT 'ATIVO'"),
        ('criado_em',         'TIMESTAMP DEFAULT CURRENT_TIMESTAMP'),
        ('atualizado_em',     'TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP'),
        ('login',             'VARCHAR(100) NULL'),
    ]:
        try:
            _col_exists = execute_query(
                "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'usuarios' AND COLUMN_NAME = %s",
                (_col_name,), fetch=True, fetch_one=True,
            ) or {}
            if _col_exists.get('cnt', 0) == 0:
                execute_query(
                    f"ALTER TABLE usuarios ADD COLUMN {_col_name} {_col_def}",
                    fetch=False,
                )
        except Exception:
            pass

    # Unique index on login
    try:
        _idx_exists = execute_query(
            "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.STATISTICS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'usuarios' AND INDEX_NAME = 'idx_login'",
            fetch=True, fetch_one=True,
        ) or {}
        if _idx_exists.get('cnt', 0) == 0:
            execute_query(
                "ALTER TABLE usuarios ADD UNIQUE INDEX idx_login (login)",
                fetch=False,
            )
    except Exception:
        pass

    # Backfill: garante login='admin' no admin padrão se estiver NULL
    try:
        execute_query(
            "UPDATE usuarios SET login='admin' WHERE tipo_usuario='ADMIN' AND (login IS NULL OR login='')",
            fetch=False,
        )
    except Exception:
        pass

    # ---- Planos de Contas ----
    _migrate("""
        CREATE TABLE IF NOT EXISTS planos_contas (
            id INT AUTO_INCREMENT PRIMARY KEY,
            nome VARCHAR(255) NOT NULL,
            descricao TEXT NULL,
            grupo_id INT NULL,
            situacao ENUM('ATIVO', 'INATIVO') NOT NULL DEFAULT 'ATIVO',
            criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            atualizado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            FOREIGN KEY (grupo_id) REFERENCES grupos_clientes(id) ON DELETE SET NULL,
            INDEX idx_grupo (grupo_id),
            INDEX idx_situacao (situacao)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    _migrate("""
        CREATE TABLE IF NOT EXISTS plano_contas_itens (
            id INT AUTO_INCREMENT PRIMARY KEY,
            plano_id INT NOT NULL,
            codigo VARCHAR(50) NOT NULL,
            descricao VARCHAR(255) NOT NULL,
            tipo ENUM('ANALITICA', 'SINTETICA') NOT NULL,
            natureza ENUM('DEVEDORA', 'CREDORA') NOT NULL,
            grupo_contabil ENUM('ATIVO', 'PASSIVO', 'PATRIMONIO_LIQUIDO', 'RECEITA', 'DESPESA') NOT NULL,
            situacao ENUM('ATIVO', 'INATIVO') NOT NULL DEFAULT 'ATIVO',
            criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (plano_id) REFERENCES planos_contas(id) ON DELETE CASCADE,
            INDEX idx_plano (plano_id),
            INDEX idx_codigo (codigo)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    # ---- Municípios ----
    _migrate("""
        CREATE TABLE IF NOT EXISTS municipios (
            id INT AUTO_INCREMENT PRIMARY KEY,
            nome VARCHAR(100) NOT NULL,
            uf CHAR(2) NOT NULL,
            site_prefeitura VARCHAR(500) DEFAULT NULL,
            situacao ENUM('ATIVO', 'INATIVO') NOT NULL DEFAULT 'ATIVO',
            criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            atualizado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            UNIQUE KEY uq_municipio_uf_nome (uf, nome)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    # ---- Contas Correntes (Conciliação Bancária) ----
    _migrate("""
        CREATE TABLE IF NOT EXISTS contas_correntes (
            id INT AUTO_INCREMENT PRIMARY KEY,
            cliente_id INT NOT NULL,
            banco_nome VARCHAR(100) NOT NULL,
            banco_codigo VARCHAR(10) NOT NULL,
            agencia VARCHAR(20) NOT NULL,
            agencia_digito VARCHAR(2) DEFAULT '',
            numero_conta VARCHAR(30) NOT NULL,
            conta_digito VARCHAR(2) NOT NULL,
            tipo ENUM('CORRENTE', 'POUPANCA') NOT NULL DEFAULT 'CORRENTE',
            saldo DECIMAL(15, 2) NOT NULL DEFAULT 0.00,
            ativa TINYINT(1) NOT NULL DEFAULT 1,
            criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            atualizado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            FOREIGN KEY (cliente_id) REFERENCES clientes(id) ON DELETE CASCADE,
            INDEX idx_cliente (cliente_id),
            INDEX idx_ativa (ativa)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    # Incremental: colunas contas_correntes
    for _col_name, _col_def in [
        ("cliente_id",    "INT NULL"),
        ("banco_nome",    "VARCHAR(100) NOT NULL DEFAULT ''"),
        ("banco_codigo",  "VARCHAR(10) NOT NULL DEFAULT ''"),
        ("agencia",       "VARCHAR(20) NOT NULL DEFAULT ''"),
        ("agencia_digito","VARCHAR(2) DEFAULT ''"),
        ("numero_conta",  "VARCHAR(30) NOT NULL DEFAULT ''"),
        ("conta_digito",  "VARCHAR(2) NOT NULL DEFAULT ''"),
        ("tipo",          "ENUM('CORRENTE','POUPANCA') NOT NULL DEFAULT 'CORRENTE'"),
        ("saldo",         "DECIMAL(15,2) NOT NULL DEFAULT 0.00"),
        ("ativa",         "TINYINT(1) NOT NULL DEFAULT 1"),
        ("criado_em",     "TIMESTAMP DEFAULT CURRENT_TIMESTAMP"),
        ("atualizado_em", "TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP"),
    ]:
        try:
            _exists = execute_query(
                "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() "
                "AND TABLE_NAME = 'contas_correntes' "
                "AND COLUMN_NAME = %s",
                (_col_name,),
                fetch=True,
                fetch_one=True,
            )
            if _exists and _exists.get('cnt', 0) == 0:
                execute_query(
                    f"ALTER TABLE contas_correntes ADD COLUMN {_col_name} {_col_def}",
                    fetch=False,
                )
        except Exception:
            pass

    # Incremental: empresa_id em conciliacoes_bancarias
    try:
        _tbl_exists = execute_query(
            "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.TABLES "
            "WHERE TABLE_SCHEMA = DATABASE() "
            "AND TABLE_NAME = 'conciliacoes_bancarias'",
            fetch=True,
            fetch_one=True,
        )
        if _tbl_exists and _tbl_exists.get('cnt', 0) > 0:
            _emp_col_exists = execute_query(
                "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() "
                "AND TABLE_NAME = 'conciliacoes_bancarias' "
                "AND COLUMN_NAME = 'empresa_id'",
                fetch=True,
                fetch_one=True,
            )
            if _emp_col_exists and _emp_col_exists.get('cnt', 0) == 0:
                execute_query(
                    "ALTER TABLE conciliacoes_bancarias "
                    "ADD COLUMN empresa_id INT NULL, "
                    "ADD INDEX idx_empresa (empresa_id)",
                    fetch=False,
                )
    except Exception:
        pass

    # ---- NF-e (Conferência de Compras) ----
    _migrate("""
        CREATE TABLE IF NOT EXISTS nfe_importacoes (
            id INT AUTO_INCREMENT PRIMARY KEY,
            cliente_id INT NULL,
            grupo_id INT NULL,
            nome_arquivo VARCHAR(500) NOT NULL,
            chave_acesso VARCHAR(44) UNIQUE NOT NULL,
            num_nota VARCHAR(20) DEFAULT '',
            serie VARCHAR(5) DEFAULT '',
            data_emissao DATE NULL,
            emit_cnpj VARCHAR(18) DEFAULT '',
            emit_nome VARCHAR(255) DEFAULT '',
            emit_uf VARCHAR(2) DEFAULT '',
            dest_cnpj VARCHAR(18) DEFAULT '',
            dest_nome VARCHAR(255) DEFAULT '',
            valor_total DECIMAL(15,2) NOT NULL DEFAULT 0.00,
            valor_icms DECIMAL(15,2) NOT NULL DEFAULT 0.00,
            valor_pis DECIMAL(15,2) NOT NULL DEFAULT 0.00,
            valor_cofins DECIMAL(15,2) NOT NULL DEFAULT 0.00,
            valor_ipi DECIMAL(15,2) NOT NULL DEFAULT 0.00,
            cfop VARCHAR(10) DEFAULT '',
            natureza_operacao VARCHAR(255) DEFAULT '',
            xml_raw MEDIUMTEXT,
            origem ENUM('UPLOAD','DROPBOX') NOT NULL DEFAULT 'UPLOAD',
            importado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            atualizado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            INDEX idx_chave (chave_acesso),
            INDEX idx_emit_cnpj (emit_cnpj),
            INDEX idx_data (data_emissao),
            INDEX idx_dest_cnpj (dest_cnpj),
            INDEX idx_cliente (cliente_id),
            INDEX idx_grupo (grupo_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    # Incremental: cliente_id / grupo_id em nfe_importacoes
    for _col, _defn in [('cliente_id', 'INT NULL'), ('grupo_id', 'INT NULL')]:
        _exists = execute_query(
            "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'nfe_importacoes' AND COLUMN_NAME = %s",
            (_col,), fetch=True, fetch_one=True,
        ) or {}
        if _exists.get('cnt', 0) == 0:
            execute_query(f"ALTER TABLE nfe_importacoes ADD COLUMN {_col} {_defn}", fetch=False)

    # Incremental: cancelada em nfe_importacoes (flag de cancelamento por evento)
    try:
        _can_exists = execute_query(
            "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'nfe_importacoes' AND COLUMN_NAME = 'cancelada'",
            fetch=True, fetch_one=True,
        ) or {}
        if _can_exists.get('cnt', 0) == 0:
            execute_query(
                "ALTER TABLE nfe_importacoes ADD COLUMN cancelada TINYINT(1) NOT NULL DEFAULT 0",
                fetch=False,
            )
    except Exception:
        pass

    # Incremental: tipo e dest_uf em nfe_importacoes (Conferência de Saídas)
    for _col, _defn in [
        ('tipo',    "ENUM('entrada','saida') NOT NULL DEFAULT 'entrada'"),
        ('dest_uf', 'VARCHAR(2) NULL'),
    ]:
        try:
            _exists = execute_query(
                "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'nfe_importacoes' AND COLUMN_NAME = %s",
                (_col,), fetch=True, fetch_one=True,
            ) or {}
            if _exists.get('cnt', 0) == 0:
                execute_query(f"ALTER TABLE nfe_importacoes ADD COLUMN {_col} {_defn}", fetch=False)
        except Exception:
            pass

    # Incremental: atualizado_em em nfe_importacoes (badge IMPORTADO/ATUALIZADO na
    # conf-compras). Alimenta a lógica: atualizado_em > importado_em → "ATUALIZADO"
    # (ex.: resumo SEFAZ que virou completa), senão "IMPORTADO". Linhas antigas
    # recebem o CURRENT_TIMESTAMP do ALTER — como = importado_em na prática, ficam
    # como "IMPORTADO" até serem de fato atualizadas.
    try:
        _atu_exists = execute_query(
            "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'nfe_importacoes' "
            "AND COLUMN_NAME = 'atualizado_em'",
            fetch=True, fetch_one=True,
        ) or {}
        if _atu_exists.get('cnt', 0) == 0:
            execute_query(
                "ALTER TABLE nfe_importacoes ADD COLUMN atualizado_em TIMESTAMP "
                "DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP",
                fetch=False,
            )
            # Alinha atualizado_em = importado_em nas linhas já existentes, para que
            # notas antigas NÃO apareçam falsamente como "ATUALIZADO".
            execute_query(
                "UPDATE nfe_importacoes SET atualizado_em = importado_em "
                "WHERE atualizado_em IS NULL OR atualizado_em <> importado_em",
                fetch=False,
            )
    except Exception:
        pass

    # Incremental: troca UNIQUE (chave_acesso) → (chave_acesso, tipo)
    try:
        _new_uk = execute_query(
            "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.STATISTICS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'nfe_importacoes' "
            "AND INDEX_NAME = 'uk_chave_tipo'",
            fetch=True, fetch_one=True,
        ) or {}
        if _new_uk.get('cnt', 0) == 0:
            try:
                execute_query("ALTER TABLE nfe_importacoes DROP INDEX chave_acesso", fetch=False)
            except Exception:
                pass
            execute_query(
                "ALTER TABLE nfe_importacoes ADD UNIQUE KEY uk_chave_tipo (chave_acesso, tipo)",
                fetch=False,
            )
    except Exception:
        pass

    # Incremental: captura SEFAZ (Fase 3) reusa a conf-compras. origem += 'SEFAZ';
    # xml_caminho = ponteiro do XML no Dropbox (SEFAZ não usa xml_raw); incompleta
    # = 1 para resumo (resNFe sem itens, porque o app nunca manifesta).
    try:
        _enum = execute_query(
            "SELECT COLUMN_TYPE AS t FROM INFORMATION_SCHEMA.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'nfe_importacoes' "
            "AND COLUMN_NAME = 'origem'",
            fetch=True, fetch_one=True,
        ) or {}
        if 'SEFAZ' not in (_enum.get('t') or ''):
            execute_query(
                "ALTER TABLE nfe_importacoes MODIFY origem "
                "ENUM('UPLOAD','DROPBOX','SEFAZ') NOT NULL DEFAULT 'UPLOAD'",
                fetch=False,
            )
    except Exception:
        pass

    for _col, _defn in [
        ('xml_caminho', 'VARCHAR(300) NULL'),
        ('incompleta',  'TINYINT(1) NOT NULL DEFAULT 0'),
    ]:
        try:
            _ex = execute_query(
                "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'nfe_importacoes' AND COLUMN_NAME = %s",
                (_col,), fetch=True, fetch_one=True,
            ) or {}
            if _ex.get('cnt', 0) == 0:
                execute_query(f"ALTER TABLE nfe_importacoes ADD COLUMN {_col} {_defn}", fetch=False)
        except Exception:
            pass

    _migrate("""
        CREATE TABLE IF NOT EXISTS nfe_itens (
            id INT AUTO_INCREMENT PRIMARY KEY,
            nfe_id INT NOT NULL,
            num_item INT NOT NULL DEFAULT 1,
            codigo_produto VARCHAR(60) DEFAULT '',
            descricao VARCHAR(255) DEFAULT '',
            ncm VARCHAR(8) DEFAULT '',
            cfop VARCHAR(4) DEFAULT '',
            unidade VARCHAR(6) DEFAULT '',
            quantidade DECIMAL(15,4) NOT NULL DEFAULT 0.0000,
            valor_unitario DECIMAL(15,4) NOT NULL DEFAULT 0.0000,
            valor_total DECIMAL(15,2) NOT NULL DEFAULT 0.00,
            valor_icms DECIMAL(15,2) NOT NULL DEFAULT 0.00,
            valor_pis DECIMAL(15,2) NOT NULL DEFAULT 0.00,
            valor_cofins DECIMAL(15,2) NOT NULL DEFAULT 0.00,
            produto_catalogo_id INT NULL,
            FOREIGN KEY (nfe_id) REFERENCES nfe_importacoes(id) ON DELETE CASCADE,
            INDEX idx_nfe (nfe_id),
            INDEX idx_ncm (ncm),
            INDEX idx_produto (codigo_produto(20))
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    # Incremental: produto_catalogo_id em nfe_itens
    _pcat_exists = execute_query(
        "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'nfe_itens' AND COLUMN_NAME = 'produto_catalogo_id'",
        fetch=True, fetch_one=True,
    ) or {}
    if _pcat_exists.get('cnt', 0) == 0:
        execute_query("ALTER TABLE nfe_itens ADD COLUMN produto_catalogo_id INT NULL", fetch=False)

    # Incremental: VALOR COMERCIAL por item. Para combustível, o custo real por
    # litro NÃO é o vUnCom da nota: o ICMS-ST (e IPI/frete/seguro/outras, menos o
    # desconto) entram no custo mas ficam fora do vProd. Ex. real (NF 1002
    # INTEGRACAO): vUnCom 2,6280, mas 8.460,00 / 3.000 = 2,8200 o litro.
    #   custo_total_item     = vProd + vICMSST + vIPI + vFrete + vSeg + vOutro - vDesc
    #   valor_unit_comercial = custo_total_item / qCom
    # NULL = ainda não calculado (item anterior ao backfill), nunca "custo zero".
    for _col_name, _col_def in [
        ('custo_total_item',     'DECIMAL(15,2) NULL'),
        ('valor_unit_comercial', 'DECIMAL(15,4) NULL'),
    ]:
        _col_exists = execute_query(
            "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'nfe_itens' "
            "AND COLUMN_NAME = %s",
            (_col_name,), fetch=True, fetch_one=True,
        ) or {}
        if _col_exists.get('cnt', 0) == 0:
            _migrate(f"ALTER TABLE nfe_itens ADD COLUMN {_col_name} {_col_def}")

    # Incremental: índice composto em nfe_itens
    _idx_vinc_exists = execute_query(
        "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.STATISTICS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'nfe_itens' AND INDEX_NAME = 'idx_nfe_pcat'",
        fetch=True, fetch_one=True,
    ) or {}
    if _idx_vinc_exists.get('cnt', 0) == 0:
        execute_query(
            "ALTER TABLE nfe_itens ADD INDEX idx_nfe_pcat (nfe_id, produto_catalogo_id)",
            fetch=False,
        )

    # Incremental: índice em importado_em. A home (painel do escritório) agrega
    # "capturadas hoje" e o sparkline de 9 dias por importado_em; sem índice era
    # full scan. Aditivo e idempotente. (O par em cte_documentos fica junto da
    # tabela dele, mais abaixo.)
    _idx_imp_exists = execute_query(
        "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.STATISTICS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'nfe_importacoes' AND INDEX_NAME = 'idx_importado'",
        fetch=True, fetch_one=True,
    ) or {}
    if _idx_imp_exists.get('cnt', 0) == 0:
        execute_query(
            "ALTER TABLE nfe_importacoes ADD INDEX idx_importado (importado_em)",
            fetch=False,
        )

    # ---- Catálogo de Produtos ----
    _migrate("""
        CREATE TABLE IF NOT EXISTS nfe_produtos_catalogo (
            id INT AUTO_INCREMENT PRIMARY KEY,
            cliente_id INT NULL,
            grupo_id INT NULL,
            codigo VARCHAR(60) DEFAULT '',
            nome VARCHAR(255) NOT NULL,
            categoria VARCHAR(100) DEFAULT '',
            subcategoria VARCHAR(100) DEFAULT '',
            tipo_uso VARCHAR(50) NULL DEFAULT NULL,
            unidade VARCHAR(6) DEFAULT '',
            ativo TINYINT(1) NOT NULL DEFAULT 1,
            criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_cli (cliente_id),
            INDEX idx_grp (grupo_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    # Incremental: tipo_uso em nfe_produtos_catalogo
    _col_exists = execute_query(
        "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'nfe_produtos_catalogo' AND COLUMN_NAME = 'tipo_uso'",
        fetch=True, fetch_one=True,
    ) or {}
    if _col_exists.get('cnt', 0) == 0:
        execute_query(
            "ALTER TABLE nfe_produtos_catalogo ADD COLUMN tipo_uso VARCHAR(50) NULL DEFAULT NULL AFTER subcategoria",
            fetch=False,
        )

    # ---- Categorias e Sub-Categorias de Produtos ----
    _migrate("""
        CREATE TABLE IF NOT EXISTS nfe_produto_categorias (
            id INT AUTO_INCREMENT PRIMARY KEY,
            nome VARCHAR(100) NOT NULL,
            ordem INT NOT NULL DEFAULT 0,
            UNIQUE KEY uk_cat_nome (nome)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    _migrate("""
        CREATE TABLE IF NOT EXISTS nfe_produto_subcategorias (
            id INT AUTO_INCREMENT PRIMARY KEY,
            categoria_id INT NOT NULL,
            nome VARCHAR(100) NOT NULL,
            ordem INT NOT NULL DEFAULT 0,
            UNIQUE KEY uk_subcat (categoria_id, nome),
            FOREIGN KEY (categoria_id) REFERENCES nfe_produto_categorias(id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    # Seed das categorias/subcategorias padrão (apenas se a tabela estiver vazia)
    _cat_count = execute_query(
        "SELECT COUNT(*) AS cnt FROM nfe_produto_categorias",
        fetch=True, fetch_one=True,
    ) or {}
    if _cat_count.get('cnt', 0) == 0:
        _DEFAULT_CATS = [
            ('Combustíveis', 0, [
                'Gasolina Comum', 'Gasolina Aditivada',
                'Etanol Comum', 'Etanol Aditivado',
                'Diesel S-500 Comum', 'Diesel S-500 Aditivado',
                'Diesel S10 Comum', 'Diesel S10 Aditivado',
            ]),
            ('Loja de Conveniência', 1, ['Cigarros', 'Sorvetes', 'Salgados', 'Outros']),
            ('Lubrificantes e Aditivos', 2, ['Lubrificantes', 'Aditivos', 'Outros']),
            ('Insumos e Despesas', 3, []),
        ]
        for _cat_nome, _cat_ordem, _subs in _DEFAULT_CATS:
            _cat_id = execute_query(
                "INSERT INTO nfe_produto_categorias (nome, ordem) VALUES (%s, %s)",
                (_cat_nome, _cat_ordem),
            )
            for _sub_i, _sub_nome in enumerate(_subs):
                execute_query(
                    "INSERT INTO nfe_produto_subcategorias (categoria_id, nome, ordem) VALUES (%s, %s, %s)",
                    (_cat_id, _sub_nome, _sub_i),
                )

    # ---- Eventos NF-e (CC-e, cancelamento, manifestação) ----
    _migrate("""
        CREATE TABLE IF NOT EXISTS nfe_eventos (
            id               INT AUTO_INCREMENT PRIMARY KEY,
            nfe_id           INT NULL,
            chave_nfe        VARCHAR(44) NOT NULL DEFAULT '',
            tp_evento        VARCHAR(6)  NOT NULL DEFAULT '',
            descricao_evento VARCHAR(150) DEFAULT '',
            seq_evento       INT NOT NULL DEFAULT 1,
            dh_evento        DATETIME NULL,
            xml_raw          MEDIUMTEXT,
            nome_arquivo     VARCHAR(500) DEFAULT '',
            criado_em        TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (nfe_id) REFERENCES nfe_importacoes(id) ON DELETE SET NULL,
            INDEX idx_chave_nfe (chave_nfe),
            INDEX idx_nfe_id (nfe_id),
            INDEX idx_tp_evento (tp_evento)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    # ---- Regras de vínculo automático (emit_cnpj + cod_xml → produto_catalogo) ----
    _migrate("""
        CREATE TABLE IF NOT EXISTS nfe_produto_vinculo (
            id INT AUTO_INCREMENT PRIMARY KEY,
            cliente_id INT NULL,
            grupo_id INT NULL,
            emit_cnpj VARCHAR(18) NOT NULL DEFAULT '',
            codigo_produto_xml VARCHAR(60) NOT NULL DEFAULT '',
            produto_catalogo_id INT NOT NULL,
            criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE KEY uk_vinculo (cliente_id, grupo_id, emit_cnpj, codigo_produto_xml),
            INDEX idx_lookup (emit_cnpj, codigo_produto_xml)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    # Incremental: ramo_atividade_id e descricao_produto_xml em nfe_produto_vinculo
    for _col_name, _col_def in [
        ('ramo_atividade_id', 'INT NULL AFTER grupo_id'),
        ('descricao_produto_xml', 'VARCHAR(500) NULL AFTER codigo_produto_xml'),
    ]:
        _col_exists = execute_query(
            "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'nfe_produto_vinculo' AND COLUMN_NAME = %s",
            (_col_name,), fetch=True, fetch_one=True,
        ) or {}
        if _col_exists.get('cnt', 0) == 0:
            execute_query(
                f"ALTER TABLE nfe_produto_vinculo ADD COLUMN {_col_name} {_col_def}",
                fetch=False,
            )

    # ---- Clone de Memorizações (Fase 3a) ----
    # Mecanismo próprio, independente de grupos_clientes: um set agrupa empresas
    # cujas memorizações devem ser idênticas. Ver migrations/012_create_memo_clone.sql.
    _migrate("""
        CREATE TABLE IF NOT EXISTS memo_clone_set (
            id        INT AUTO_INCREMENT PRIMARY KEY,
            criado_em TIMESTAMP NULL DEFAULT CURRENT_TIMESTAMP
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    _migrate("""
        CREATE TABLE IF NOT EXISTS memo_clone_membro (
            id         INT AUTO_INCREMENT PRIMARY KEY,
            set_id     INT NOT NULL,
            cliente_id INT NOT NULL,
            criado_em  TIMESTAMP NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE KEY uk_membro_cliente (cliente_id),
            INDEX idx_set (set_id),
            CONSTRAINT fk_memo_clone_membro_set
                FOREIGN KEY (set_id) REFERENCES memo_clone_set(id) ON DELETE CASCADE,
            CONSTRAINT fk_memo_clone_membro_cliente
                FOREIGN KEY (cliente_id) REFERENCES clientes(id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    _migrate("""
        CREATE TABLE IF NOT EXISTS memo_clone_op (
            id        INT AUTO_INCREMENT PRIMARY KEY,
            set_id    INT NOT NULL,
            criado_em TIMESTAMP NULL DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_set (set_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    _migrate("""
        CREATE TABLE IF NOT EXISTS memo_clone_regras_bkp_fase3a (
            id                 INT AUTO_INCREMENT PRIMARY KEY,
            op_id              INT NOT NULL,
            acao               VARCHAR(10) NOT NULL,
            vinculo_id         INT NULL,
            cliente_id         INT NOT NULL,
            emit_cnpj          VARCHAR(18) NOT NULL,
            codigo_produto_xml VARCHAR(60) NOT NULL,
            produto_antes      INT NULL,
            produto_depois     INT NOT NULL,
            backup_em          TIMESTAMP NULL DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_op (op_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    _migrate("""
        CREATE TABLE IF NOT EXISTS memo_clone_itens_bkp_fase3a (
            id             INT AUTO_INCREMENT PRIMARY KEY,
            op_id          INT NOT NULL,
            item_id        INT NOT NULL,
            produto_antes  INT NULL,
            produto_depois INT NOT NULL,
            cliente_id     INT NULL,
            emit_cnpj      VARCHAR(18) NULL,
            codigo_produto VARCHAR(60) NULL,
            backup_em      TIMESTAMP NULL DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_op (op_id),
            INDEX idx_item (item_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    # NOTA (D3.1 Etapa 3): a DDL da gestão do conjunto (memo_clone_set.nome,
    # memo_clone_membro.corte_data, memo_desvinculo_op, memo_desvinculo_bkp) foi
    # DELIBERADAMENTE mantida FORA do boot — vive em
    # migrations/2026_08_memo_gestao_conjunto.py e roda por ordem explícita do
    # Anderson, não no deploy. O código é schema-safe: a tela degrada para
    # "Conjunto #id" sem a coluna e os endpoints novos avisam se as tabelas
    # faltarem. Depois de validado em produção, um follow-up dobra a DDL aqui.

    # ---- Cadastros Adicionais de Clientes ----
    _migrate("""
        CREATE TABLE IF NOT EXISTS cadastros_adicionais_clientes (
            id INT AUTO_INCREMENT PRIMARY KEY,
            cliente_id INT NOT NULL,
            tipo VARCHAR(100) NOT NULL,
            campo VARCHAR(150) NOT NULL,
            valor VARCHAR(255) NULL,
            data_referencia DATE NULL,
            observacoes TEXT NULL,
            ativo TINYINT(1) NOT NULL DEFAULT 1,
            criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (cliente_id) REFERENCES clientes(id) ON DELETE CASCADE,
            INDEX idx_cliente_id (cliente_id),
            INDEX idx_tipo (tipo)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    # ---- Sócios de Clientes ----
    _migrate("""
        CREATE TABLE IF NOT EXISTS socios_clientes (
            id INT AUTO_INCREMENT PRIMARY KEY,
            cliente_id INT NOT NULL,
            nome VARCHAR(255) NOT NULL,
            cpf VARCHAR(14) NOT NULL,
            email VARCHAR(255) NULL,
            telefone VARCHAR(20) NULL,
            percentual_participacao DECIMAL(5,2) NOT NULL,
            responsavel TINYINT(1) NOT NULL DEFAULT 0,
            ativo TINYINT(1) NOT NULL DEFAULT 1,
            criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (cliente_id) REFERENCES clientes(id) ON DELETE CASCADE,
            INDEX idx_cliente_id (cliente_id),
            INDEX idx_cpf (cpf)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    # ---- Cadastro de CONTADOR + vínculo N:N cliente <-> contador ----
    # "Contador" é um CADASTRO de cliente marcado (is_contador=1) com o
    # certificado DELE. Um cliente aponta para vários contadores.
    _col_contador = execute_query(
        "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'clientes' "
        "AND COLUMN_NAME = 'is_contador'",
        fetch=True, fetch_one=True,
    ) or {}
    if _col_contador.get('cnt', 0) == 0:
        _migrate("ALTER TABLE clientes ADD COLUMN is_contador TINYINT(1) NOT NULL DEFAULT 0")

    _migrate("""
        CREATE TABLE IF NOT EXISTS cliente_contadores (
            id          INT AUTO_INCREMENT PRIMARY KEY,
            cliente_id  INT          NOT NULL,
            contador_id INT          NOT NULL,
            finalidade  VARCHAR(30)  NULL,
            criado_em   DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE KEY uq_cliente_contador (cliente_id, contador_id),
            KEY ix_cc_contador (contador_id),
            CONSTRAINT fk_cc_cliente  FOREIGN KEY (cliente_id)  REFERENCES clientes(id) ON DELETE CASCADE,
            CONSTRAINT fk_cc_contador FOREIGN KEY (contador_id) REFERENCES clientes(id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    # ---- Desativação de GRUPO (08/10/2026): quem, quando e por quê ----
    # A última desativação fica no grupo; o histórico completo vai para o
    # logs_sistema (escrita.desativou_grupo / escrita.reativou_grupo).
    for _col, _ddl in (
        ('desativado_em', 'DATETIME NULL'),
        ('desativado_por', 'INT NULL'),
        ('motivo_desativacao', 'VARCHAR(40) NULL'),
        ('motivo_desativacao_obs', 'VARCHAR(255) NULL'),
        ('empresas_desativadas', 'TEXT NULL'),   # JSON: ids que o grupo inativou
    ):
        _c = execute_query(
            "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'grupos_clientes' "
            "AND COLUMN_NAME = %s", (_col,), fetch=True, fetch_one=True,
        ) or {}
        if _c.get('cnt', 0) == 0:
            _migrate(f"ALTER TABLE grupos_clientes ADD COLUMN {_col} {_ddl}")

    # Incremental: coluna telefone em socios_clientes
    try:
        _telefone_socio_exists = execute_query(
            "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'socios_clientes' AND COLUMN_NAME = 'telefone'",
            fetch=True, fetch_one=True,
        ) or {}
        if _telefone_socio_exists.get('cnt', 0) == 0:
            execute_query(
                "ALTER TABLE socios_clientes ADD COLUMN telefone VARCHAR(20) NULL AFTER email",
                fetch=False,
            )
    except Exception:
        pass

    # Incremental (12/10/2026): qualificação e entrada vêm da Receita (QSA) e
    # eram descartadas; a SAÍDA substitui o "excluir" — ex-sócio fica com
    # ativo=0 e data_saida, e o histórico de quem já foi sócio não some.
    for _col_name, _col_def in [
        ('qualificacao', 'VARCHAR(80) NULL'),
        ('data_entrada', 'DATE NULL'),
        ('data_saida',   'DATE NULL'),
    ]:
        _c = execute_query(
            "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'socios_clientes' "
            "AND COLUMN_NAME = %s", (_col_name,), fetch=True, fetch_one=True,
        ) or {}
        if _c.get('cnt', 0) == 0:
            _migrate(f"ALTER TABLE socios_clientes ADD COLUMN {_col_name} {_col_def}")

    # 12/10/2026: sócio EMPRESA (desde 07/10) tem CNPJ formatado de 18
    # caracteres e a coluna cpf era VARCHAR(14) — o INSERT falhava calado e a
    # empresa nunca entrava como sócia. Alarga para 20.
    _cpf_len = execute_query(
        "SELECT CHARACTER_MAXIMUM_LENGTH AS n FROM INFORMATION_SCHEMA.COLUMNS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'socios_clientes' AND COLUMN_NAME = 'cpf'",
        fetch=True, fetch_one=True) or {}
    if (_cpf_len.get('n') or 20) < 20:
        _migrate("ALTER TABLE socios_clientes MODIFY cpf VARCHAR(20) NOT NULL")

    # 14/10/2026 (sócios, passo 3): o que é do VÍNCULO — capital que o sócio
    # tem na empresa e o pró-labore mensal que ela paga a ele.
    for _col_name, _col_def in [
        ('capital_valor', 'DECIMAL(15,2) NULL'),
        ('pro_labore',    'DECIMAL(12,2) NULL'),
    ]:
        _c = execute_query(
            "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'socios_clientes' "
            "AND COLUMN_NAME = %s", (_col_name,), fetch=True, fetch_one=True,
        ) or {}
        if _c.get('cnt', 0) == 0:
            _migrate(f"ALTER TABLE socios_clientes ADD COLUMN {_col_name} {_col_def}")

    # 14/10/2026: CONTABILIDADES — escritórios de onde os clientes vieram
    # (concorrentes). Serve para alguém, no futuro, ir atrás de informação da
    # empresa com quem cuidava dela antes. Toda empresa CLIENTE PJ tem
    # "aberta pela casa" OU a contabilidade anterior (avulso não precisa).
    _migrate("""
        CREATE TABLE IF NOT EXISTS contabilidades (
            id INT AUTO_INCREMENT PRIMARY KEY,
            nome VARCHAR(150) NOT NULL,
            cnpj VARCHAR(18) NULL,
            contato VARCHAR(120) NULL,
            telefone VARCHAR(20) NULL,
            email VARCHAR(150) NULL,
            cidade VARCHAR(80) NULL,
            uf CHAR(2) NULL,
            observacoes TEXT NULL,
            situacao VARCHAR(10) NOT NULL DEFAULT 'ATIVO',
            criado_por INT NULL,
            criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            alterado_por INT NULL,
            alterado_em TIMESTAMP NULL DEFAULT NULL ON UPDATE CURRENT_TIMESTAMP,
            INDEX idx_contabilidades_nome (nome)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    _c = execute_query(
        "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'clientes' "
        "AND COLUMN_NAME = 'contabilidade_anterior_id'", fetch=True, fetch_one=True) or {}
    if _c.get('cnt', 0) == 0:
        _migrate("ALTER TABLE clientes ADD COLUMN contabilidade_anterior_id INT NULL, "
                 "ADD INDEX idx_clientes_contab_anterior (contabilidade_anterior_id)")

    # 14/10/2026 (matriz e filiais): filial SEM certificado próprio captura NF-e
    # e CT-e pelo certificado da raiz (8 dígitos do CNPJ). Os botões dela moram
    # aqui — cada filial liga/desliga a sua captura e a sua Ciência. Sem linha =
    # padrão: captura ligada e Ciência igual à do certificado da raiz. NULL = padrão.
    _migrate("""
        CREATE TABLE IF NOT EXISTS dfe_captura_raiz (
            cliente_id INT PRIMARY KEY,
            modo_automatico TINYINT(1) NULL,
            manifesta_ciencia TINYINT(1) NULL,
            manifesta_por VARCHAR(120) NULL,   -- NOME de quem ligou, como em dfe_certificados
            manifesta_em DATETIME NULL,
            alterado_por INT NULL,
            alterado_em DATETIME NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)

    # 14/10/2026 (tipo jurídico, fase A): a NATUREZA JURÍDICA da Receita —
    # código da tabela (2062 = Ltda, 2054 = S/A Fechada...) e a descrição.
    # A busca do CNPJ já trazia e o formulário descartava. utils/natureza.py
    # transforma o código em família (S/A, Ltda, individual...).
    for _col_name, _col_def in [
        ('natureza_codigo',   'CHAR(4) NULL'),
        ('natureza_juridica', 'VARCHAR(120) NULL'),
        ('natureza_em',       'DATETIME NULL'),
    ]:
        _c = execute_query(
            "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'clientes' "
            "AND COLUMN_NAME = %s", (_col_name,), fetch=True, fetch_one=True) or {}
        if _c.get('cnt', 0) == 0:
            _migrate(f"ALTER TABLE clientes ADD COLUMN {_col_name} {_col_def}")

    # 14/10/2026 (sócios, passo 3): dados da PESSOA física — os que o contrato
    # social, a Junta e o gov.br pedem. Uma linha por cadastro PF (1:1 com
    # clientes), fora da tabela clientes para não pesar nas 316 PJ.
    _migrate("""
        CREATE TABLE IF NOT EXISTS clientes_pf_dados (
            cliente_id INT PRIMARY KEY,
            data_nascimento DATE NULL,
            rg VARCHAR(20) NULL,
            rg_orgao VARCHAR(20) NULL,
            estado_civil VARCHAR(20) NULL,
            regime_bens VARCHAR(30) NULL,
            nacionalidade VARCHAR(40) NULL,
            profissao VARCHAR(80) NULL,
            nome_mae VARCHAR(255) NULL,
            nivel_govbr VARCHAR(10) NULL,
            alterado_por INT NULL,
            alterado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)

    # 19/10/2026: contabilidades com endereço completo e vários contatos.
    for _col_name, _col_def in [
        ('nome_fantasia', 'VARCHAR(150) NULL AFTER nome'), ('cep', 'VARCHAR(9) NULL AFTER email'),
        ('logradouro', 'VARCHAR(150) NULL AFTER cep'), ('numero', 'VARCHAR(20) NULL AFTER logradouro'),
        ('complemento', 'VARCHAR(100) NULL AFTER numero'), ('bairro', 'VARCHAR(80) NULL AFTER complemento'),
    ]:
        _c = execute_query(
            "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
            "AND TABLE_NAME = 'contabilidades' AND COLUMN_NAME = %s", (_col_name,), fetch=True, fetch_one=True) or {}
        if _c.get('cnt', 0) == 0:
            _migrate(f"ALTER TABLE contabilidades ADD COLUMN {_col_name} {_col_def}")
    _migrate("""
        CREATE TABLE IF NOT EXISTS contabilidade_contatos (
            id INT AUTO_INCREMENT PRIMARY KEY,
            contabilidade_id INT NOT NULL,
            nome VARCHAR(120) NOT NULL,
            funcao VARCHAR(40) NULL,
            telefone VARCHAR(20) NULL,
            email VARCHAR(150) NULL,
            principal TINYINT(1) NOT NULL DEFAULT 0,
            criado_por INT NULL,
            criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            KEY idx_contab_contatos (contabilidade_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)

    # 19/10/2026: listas fechadas do cadastro da pessoa (nacionalidade,
    # profissão, órgão emissor) — a equipe escolhe, só o admin inclui. E a UF
    # do RG em coluna própria (o órgão guarda só a sigla).
    _migrate("""
        CREATE TABLE IF NOT EXISTS cadastro_opcoes (
            id INT AUTO_INCREMENT PRIMARY KEY,
            tipo VARCHAR(20) NOT NULL,
            nome VARCHAR(80) NOT NULL,
            criado_por INT NULL,
            criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE KEY uq_cadastro_opcoes (tipo, nome)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    from models.pessoa_dados import OPCOES_INICIAIS
    for _tipo, _nomes in OPCOES_INICIAIS.items():
        for _nome in _nomes:
            _migrate("INSERT IGNORE INTO cadastro_opcoes (tipo, nome) VALUES (%s, %s)"
                     % (repr(_tipo), repr(_nome)))
    _c = execute_query(
        "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'clientes_pf_dados' "
        "AND COLUMN_NAME = 'rg_uf'", fetch=True, fetch_one=True) or {}
    if _c.get('cnt', 0) == 0:
        _migrate("ALTER TABLE clientes_pf_dados ADD COLUMN rg_uf CHAR(2) NULL AFTER rg_orgao")
    # Cônjuge (11/11/2026): só CPF e nome, opcionais — "se alguém for cadastrar digitando o CPF já
    # inicia o cadastro com o nome" (Anderson).
    _c = execute_query(
        "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'clientes_pf_dados' "
        "AND COLUMN_NAME = 'conjuge_cpf'", fetch=True, fetch_one=True) or {}
    if _c.get('cnt', 0) == 0:
        _migrate("ALTER TABLE clientes_pf_dados ADD COLUMN conjuge_cpf VARCHAR(14) NULL, "
                 "ADD COLUMN conjuge_nome VARCHAR(255) NULL, ADD KEY idx_pf_conjuge_cpf (conjuge_cpf)")
    # 17/11/2026: dados pessoais completos (Anderson: "está pobre demais os dados pessoais") — identificação
    # (sexo, naturalidade, pai, nome social), eSocial do sócio com pró-labore (PIS/NIT, grau de instrução,
    # raça/cor) e procuração no e-CAC. Tudo opcional. Mesma lista de migrations/clientes_pf_dados_17_11.py.
    _tem = {r['Field'] for r in (execute_query('SHOW COLUMNS FROM clientes_pf_dados', fetch=True) or [])}
    for _col_name, _col_def in [
        ('sexo', "CHAR(1) NULL COMMENT 'M/F'"), ('naturalidade_cidade', 'VARCHAR(80) NULL'), ('naturalidade_uf', 'CHAR(2) NULL'),
        ('nome_pai', 'VARCHAR(255) NULL'), ('nome_social', 'VARCHAR(255) NULL'),
        ('pis_nit', "VARCHAR(14) NULL COMMENT 'PIS/PASEP/NIT (eSocial)'"),
        ('grau_instrucao', "VARCHAR(2) NULL COMMENT 'tabela 1 do eSocial (01-12)'"),
        ('raca_cor', "CHAR(1) NULL COMMENT 'tabela do eSocial (1-6)'"),
        ('ecac_procuracao_ate', "DATE NULL COMMENT 'procuracao eletronica no e-CAC vale ate'"),
    ]:
        if _col_name not in _tem:
            _migrate(f"ALTER TABLE clientes_pf_dados ADD COLUMN {_col_name} {_col_def}")
    # Documentos de identificação da pessoa (19/10/2026): vários por pessoa
    # (RG, CIN, CNH, conselho...), um marcado para o contrato.
    _migrate("""
        CREATE TABLE IF NOT EXISTS clientes_pf_documentos (
            id INT AUTO_INCREMENT PRIMARY KEY,
            cliente_id INT NOT NULL,
            tipo VARCHAR(12) NOT NULL,
            numero VARCHAR(30) NOT NULL,
            orgao VARCHAR(20) NULL,
            uf CHAR(2) NULL,
            contrato TINYINT(1) NOT NULL DEFAULT 0,
            alterado_por INT NULL,
            alterado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            KEY idx_pf_docs_cliente (cliente_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)

    # 17/11/2026: validade do documento (CNH, passaporte, RNM) para avisar quando vence
    _tem = {r['Field'] for r in (execute_query('SHOW COLUMNS FROM clientes_pf_documentos', fetch=True) or [])}
    if 'validade' not in _tem:
        _migrate("ALTER TABLE clientes_pf_documentos ADD COLUMN validade DATE NULL COMMENT 'CNH, passaporte, RNM: valido ate'")

    # Fila "Sócios a cadastrar" (12/10/2026): o quadro de sócios da Receita das
    # empresas sem sócio, uma linha por empresa x sócio. A Receita esconde o
    # meio do CPF, então a pessoa é completada UMA vez pela equipe e ligada a
    # todas as empresas dela (chave = mesma pessoa em empresas diferentes).
    # status: pendente | vinculado | administrador (não é dono de cotas) | ignorado
    _migrate("""
        CREATE TABLE IF NOT EXISTS socios_fila (
            id INT AUTO_INCREMENT PRIMARY KEY,
            cliente_id INT NOT NULL,
            chave VARCHAR(120) NOT NULL,
            tipo CHAR(2) NOT NULL,
            nome VARCHAR(255) NOT NULL,
            doc VARCHAR(20) NULL,
            qualificacao VARCHAR(80) NULL,
            data_entrada DATE NULL,
            status VARCHAR(15) NOT NULL DEFAULT 'pendente',
            socio_id INT NULL,
            resolvido_por INT NULL,
            resolvido_em DATETIME NULL,
            criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE KEY uk_socios_fila (cliente_id, chave),
            INDEX idx_socios_fila_status (status, chave)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)

    # ---- Cadastros ANP ----
    _migrate("""
        CREATE TABLE IF NOT EXISTS cadastros_anp (
            id INT AUTO_INCREMENT PRIMARY KEY,
            cliente_id INT NOT NULL,
            situacao VARCHAR(100) NULL,
            autorizacao VARCHAR(100) NULL,
            cnpj_anp VARCHAR(18) NULL,
            razao_social VARCHAR(255) NULL,
            nome_fantasia VARCHAR(255) NULL,
            endereco VARCHAR(255) NULL,
            complemento VARCHAR(100) NULL,
            bairro VARCHAR(100) NULL,
            municipio_uf VARCHAR(100) NULL,
            cep VARCHAR(10) NULL,
            nr_despacho VARCHAR(50) NULL,
            data_publicacao DATE NULL,
            bandeira VARCHAR(100) NULL,
            data_inicio_bandeira DATE NULL,
            tipo_posto VARCHAR(20) NULL,
            pmqc VARCHAR(50) NULL,
            delivery VARCHAR(10) NULL,
            latitude VARCHAR(30) NULL,
            longitude VARCHAR(30) NULL,
            data_emissao DATETIME NULL,
            fonte ENUM('PDF','MANUAL','DROPBOX') NOT NULL DEFAULT 'MANUAL',
            criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            atualizado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            FOREIGN KEY (cliente_id) REFERENCES clientes(id) ON DELETE CASCADE,
            INDEX idx_cliente_id (cliente_id),
            INDEX idx_autorizacao (autorizacao)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    # ---- Sócios do Cadastro ANP ----
    _migrate("""
        CREATE TABLE IF NOT EXISTS cadastros_anp_socios (
            id INT AUTO_INCREMENT PRIMARY KEY,
            cadastro_anp_id INT NOT NULL,
            nome VARCHAR(255) NOT NULL,
            FOREIGN KEY (cadastro_anp_id) REFERENCES cadastros_anp(id) ON DELETE CASCADE,
            INDEX idx_cadastro_anp_id (cadastro_anp_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    # ---- Produtos do Cadastro ANP ----
    _migrate("""
        CREATE TABLE IF NOT EXISTS cadastros_anp_produtos (
            id INT AUTO_INCREMENT PRIMARY KEY,
            cadastro_anp_id INT NOT NULL,
            produto VARCHAR(255) NOT NULL,
            tancagem_m3 DECIMAL(10,3) NULL,
            bicos INT NULL,
            FOREIGN KEY (cadastro_anp_id) REFERENCES cadastros_anp(id) ON DELETE CASCADE,
            INDEX idx_cadastro_anp_id (cadastro_anp_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    # ---- Contratos ----
    _migrate("""
        CREATE TABLE IF NOT EXISTS contratos (
            id INT AUTO_INCREMENT PRIMARY KEY,
            cliente_id INT NOT NULL,
            numero_contrato VARCHAR(50) NOT NULL,
            tipo_servico VARCHAR(100) NOT NULL,
            valor_mensal DECIMAL(10,2) NULL,
            data_inicio DATE NULL,
            data_fim DATE NULL,
            situacao VARCHAR(20) NOT NULL DEFAULT 'Ativo',
            observacoes TEXT NULL,
            data_criacao TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_cliente_id (cliente_id),
            INDEX idx_situacao (situacao)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    # ---- Controle de Acesso ----
    _migrate("""
        CREATE TABLE IF NOT EXISTS perfis_acesso (
            id INT AUTO_INCREMENT PRIMARY KEY,
            nome VARCHAR(100) NOT NULL,
            descricao TEXT NULL,
            situacao ENUM('ATIVO','INATIVO') NOT NULL DEFAULT 'ATIVO',
            criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE KEY uk_perfil_nome (nome)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    _migrate("""
        CREATE TABLE IF NOT EXISTS perfil_permissoes (
            id INT AUTO_INCREMENT PRIMARY KEY,
            perfil_id INT NOT NULL,
            permissao_codigo VARCHAR(100) NOT NULL,
            FOREIGN KEY (perfil_id) REFERENCES perfis_acesso(id) ON DELETE CASCADE,
            UNIQUE KEY uk_perm (perfil_id, permissao_codigo)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    _migrate("""
        CREATE TABLE IF NOT EXISTS usuario_perfis (
            id INT AUTO_INCREMENT PRIMARY KEY,
            usuario_id INT NOT NULL,
            perfil_id INT NOT NULL,
            FOREIGN KEY (usuario_id) REFERENCES usuarios(id) ON DELETE CASCADE,
            FOREIGN KEY (perfil_id) REFERENCES perfis_acesso(id) ON DELETE CASCADE,
            UNIQUE KEY uk_usuario_perfil (usuario_id, perfil_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    _migrate("""
        CREATE TABLE IF NOT EXISTS usuario_empresas_permitidas (
            id INT AUTO_INCREMENT PRIMARY KEY,
            usuario_id INT NOT NULL,
            cliente_id INT NOT NULL,
            FOREIGN KEY (usuario_id) REFERENCES usuarios(id) ON DELETE CASCADE,
            FOREIGN KEY (cliente_id) REFERENCES clientes(id) ON DELETE CASCADE,
            UNIQUE KEY uk_usuario_empresa (usuario_id, cliente_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    _migrate("""
        CREATE TABLE IF NOT EXISTS scheduler_import_log (
            id          INT AUTO_INCREMENT PRIMARY KEY,
            iniciado_em DATETIME NOT NULL,
            concluido_em DATETIME,
            departamento VARCHAR(60) NOT NULL,
            origem      VARCHAR(20) NOT NULL DEFAULT 'agendado',
            usuario_id  INT,
            ok          INT NOT NULL DEFAULT 0,
            dup         INT NOT NULL DEFAULT 0,
            err         INT NOT NULL DEFAULT 0,
            moved_ok    INT NOT NULL DEFAULT 0,
            moved_err   INT NOT NULL DEFAULT 0,
            skipped     INT NOT NULL DEFAULT 0,
            detalhes    LONGTEXT,
            FOREIGN KEY (usuario_id) REFERENCES usuarios(id) ON DELETE SET NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    _migrate("""
        CREATE TABLE IF NOT EXISTS app_config (
            chave   VARCHAR(100) PRIMARY KEY,
            valor   TEXT NOT NULL,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    # ---- Vínculo de Certificado Digital (.pfx) por empresa ----
    _migrate("""
        CREATE TABLE IF NOT EXISTS dfe_certificados (
            id             INT AUTO_INCREMENT PRIMARY KEY,
            cliente_id     INT NOT NULL,
            cnpj           VARCHAR(14) NOT NULL,
            tipo_doc       ENUM('CNPJ','CPF') NOT NULL DEFAULT 'CNPJ',
            senha_cifrada  VARBINARY(512) NOT NULL,
            dropbox_path   VARCHAR(500) NOT NULL,
            validade       DATE NULL,
            criado_em      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            atualizado_em  TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            UNIQUE KEY uq_cliente (cliente_id),
            INDEX idx_cnpj (cnpj),
            CONSTRAINT fk_dfecert_cliente FOREIGN KEY (cliente_id)
                REFERENCES clientes(id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    # Incremental: flags de captura automática de DFe (opt-in ligado por padrão).
    # Fatal via _migrate: o pré-check no INFORMATION_SCHEMA mantém a idempotência
    # (só altera se a coluna faltar); uma falha REAL do ALTER aborta o boot.
    for _col_name, _col_def in [
        ('modo_automatico', 'TINYINT(1) NOT NULL DEFAULT 1'),
        ('ativo',           'TINYINT(1) NOT NULL DEFAULT 1'),
        # Fase 2: vínculo por PROCURAÇÃO (titular do .pfx ≠ empresa). Default 0 —
        # todo vínculo anterior continua sendo "titular == empresa".
        ('procuracao',      'TINYINT(1) NOT NULL DEFAULT 0'),
        # 02/09/2026 — o cliente AUTORIZOU a Ciência da Operação (210210) ser
        # manifestada em nome dele no momento da captura. Default 0: ninguém
        # nasce autorizado, e a regra da casa continua sendo NÃO manifestar
        # para quem não ligou. Quem ligou e quando ficam gravados aqui porque
        # é ato fiscal em nome de terceiro — daqui a seis meses ninguém vai
        # lembrar se houve autorização ou se alguém clicou sem pensar.
        ('manifesta_ciencia',     'TINYINT(1) NOT NULL DEFAULT 0'),
        ('manifesta_por',         'VARCHAR(120) NULL'),
        ('manifesta_em',          'DATETIME NULL'),
    ]:
        _col_exists = execute_query(
            "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'dfe_certificados' "
            "AND COLUMN_NAME = %s",
            (_col_name,), fetch=True, fetch_one=True,
        ) or {}
        if _col_exists.get('cnt', 0) == 0:
            _migrate(f"ALTER TABLE dfe_certificados ADD COLUMN {_col_name} {_col_def}")

    # ---- Controle de NSU consumido por empresa (schema idêntico ao motor NH) ----
    # Colunas ult_consulta/proximo_permitido/ult_status batem com o SQL_NSU_OK/656
    # do NH: proximo_permitido é a trava de cota (SEFAZ pede aguardar 1h no 656).
    _migrate("""
        CREATE TABLE IF NOT EXISTS dfe_nsu (
            id                INT AUTO_INCREMENT PRIMARY KEY,
            cliente_id        INT           NOT NULL,
            cnpj              VARCHAR(14)   NOT NULL,
            ult_nsu           BIGINT        NOT NULL DEFAULT 0,
            max_nsu           BIGINT        NOT NULL DEFAULT 0,
            ult_consulta      DATETIME      NULL,
            proximo_permitido DATETIME      NULL,
            ult_status        VARCHAR(255)  NULL,
            atualizado_em     TIMESTAMP     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            UNIQUE KEY uq_nsu_cliente (cliente_id),
            KEY ix_nsu_cnpj (cnpj),
            CONSTRAINT fk_dfensu_cliente FOREIGN KEY (cliente_id)
                REFERENCES clientes(id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    # ---- Documentos DFe (SÓ notas; eventos vão em dfe_eventos) ----------------
    # Schema idêntico ao motor NH (colunas tipo/xml_caminho/manifesto/conferido).
    # UNIQUE(chave): resumo + completa da mesma nota viram UMA linha; o upsert
    # (Fase 2) nunca rebaixa completa→resumo e NÃO mexe em situacao (preserva
    # 'cancelada' setada por evento). Cabeçalho no banco p/ a Conferência de
    # Compras listar por emissor/valor sem abrir o XML (arquivo fica no Dropbox).
    # expurgado/expurgado_em: aditivos do Qualicontax p/ o expurgo em lote
    # (apaga o XML, mantém o registro e marca quando foi apagado).
    _migrate("""
        CREATE TABLE IF NOT EXISTS dfe_documentos (
            id                INT AUTO_INCREMENT PRIMARY KEY,
            cliente_id        INT           NOT NULL,
            chave             CHAR(44)      NOT NULL,
            tipo              VARCHAR(6)    NOT NULL,
            nsu               BIGINT        NULL,
            schema_dfe        VARCHAR(40)   NULL,
            resumo            TINYINT(1)    NOT NULL DEFAULT 0,
            numero            VARCHAR(20)   NULL,
            serie             VARCHAR(6)    NULL,
            modelo            VARCHAR(4)    NULL,
            dh_emissao        DATETIME      NULL,
            emit_cnpj         VARCHAR(14)   NULL,
            emit_nome         VARCHAR(160)  NULL,
            dest_cnpj         VARCHAR(14)   NULL,
            valor_total       DECIMAL(14,2) NULL,
            situacao          VARCHAR(20)   NOT NULL DEFAULT 'autorizado',
            manifesto         VARCHAR(20)   NULL,
            xml_caminho       VARCHAR(300)  NULL,
            xml_expira_em     DATE          NULL,
            expurgado         TINYINT(1)    NOT NULL DEFAULT 0,
            expurgado_em      DATE          NULL,
            conferido         TINYINT(1)    NOT NULL DEFAULT 0,
            criado_em         TIMESTAMP     NOT NULL DEFAULT CURRENT_TIMESTAMP,
            atualizado_em     TIMESTAMP     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            UNIQUE KEY uq_doc_chave (chave),
            KEY ix_doc_cliente (cliente_id),
            KEY ix_doc_tipo (tipo),
            KEY ix_doc_emit (emit_cnpj),
            KEY ix_doc_dh (dh_emissao),
            KEY ix_doc_situacao (situacao),
            KEY ix_doc_expira (xml_expira_em),
            CONSTRAINT fk_dfedoc_cliente FOREIGN KEY (cliente_id)
                REFERENCES clientes(id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    # ---- Itens/produtos de cada documento (schema idêntico ao motor NH) -------
    # cod_anp/produto_id são específicos do NH (combustível): ficam NULL aqui,
    # mas mantidos para o INSERT do motor da Fase 2 casar sem reescrita.
    _migrate("""
        CREATE TABLE IF NOT EXISTS dfe_itens (
            id                INT AUTO_INCREMENT PRIMARY KEY,
            documento_id      INT            NOT NULL,
            n_item            INT            NOT NULL,
            produto_xml       VARCHAR(160)   NULL,
            cprod_fornecedor  VARCHAR(60)    NULL,
            cean              VARCHAR(20)    NULL,
            cod_anp           VARCHAR(12)    NULL,
            produto_id        INT            NULL,
            ncm               VARCHAR(10)    NULL,
            unidade           VARCHAR(6)     NULL,
            quantidade        DECIMAL(15,4)  NULL,
            valor_unitario    DECIMAL(15,6)  NULL,
            valor_total       DECIMAL(14,2)  NULL,
            criado_em         TIMESTAMP      NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE KEY uq_item (documento_id, n_item),
            KEY ix_item_anp (cod_anp),
            KEY ix_item_produto (produto_id),
            CONSTRAINT fk_dfeitem_doc FOREIGN KEY (documento_id)
                REFERENCES dfe_documentos(id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    # ---- Eventos (procEventoNFe): 1 linha por evento, histórico com data/nSeq --
    # Tabela isolada (uma nota tem VÁRIOS eventos). UNIQUE(chave_evento). Liga na
    # nota por ch_nfe (valor, não FK): o evento pode chegar ANTES da nota. O
    # cancelamento também faz UPDATE dfe_documentos SET situacao='cancelada'.
    _migrate("""
        CREATE TABLE IF NOT EXISTS dfe_eventos (
            id            INT           AUTO_INCREMENT PRIMARY KEY,
            cliente_id    INT           NOT NULL,
            chave_evento  VARCHAR(60)   NOT NULL,
            ch_nfe        CHAR(44)      NOT NULL,
            tp_evento     VARCHAR(6)    NULL,
            n_seq         INT           NULL,
            descricao     VARCHAR(160)  NULL,
            dh_evento     DATETIME      NULL,
            nsu           BIGINT        NULL,
            schema_dfe    VARCHAR(40)   NULL,
            org_cnpj      VARCHAR(14)   NULL,
            xml_caminho   VARCHAR(300)  NULL,
            xml_expira_em DATE          NULL,
            criado_em     TIMESTAMP     NOT NULL DEFAULT CURRENT_TIMESTAMP,
            atualizado_em TIMESTAMP     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            UNIQUE KEY uq_chave_evento (chave_evento),
            KEY ix_ev_chnfe (ch_nfe),
            KEY ix_ev_tp (tp_evento),
            KEY ix_ev_expira (xml_expira_em),
            CONSTRAINT fk_dfeev_cliente FOREIGN KEY (cliente_id)
                REFERENCES clientes(id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    # Incremental (Fase 1 da reorganização do Dropbox): o XML do evento passa a
    # morar NO BANCO, como já acontece em nfe_importacoes/nfe_eventos/cte_documentos.
    # Antes disso o evento dependia 100% do arquivo em xml_caminho — mover a pasta
    # (ou a janela de 90 dias da SEFAZ em xml_expira_em) apagava o documento na
    # prática. MEDIUMTEXT NULL: mesmo tipo dos outros xml_raw; NULL = ainda não
    # preenchido (backfill), nunca "não existe".
    _col_exists = execute_query(
        "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'dfe_eventos' "
        "AND COLUMN_NAME = 'xml_raw'",
        fetch=True, fetch_one=True,
    ) or {}
    if _col_exists.get('cnt', 0) == 0:
        _migrate("ALTER TABLE dfe_eventos ADD COLUMN xml_raw MEDIUMTEXT NULL")

    # ---- Log de consultas de DFe (schema idêntico ao dfe_log do NH) -----------
    # Uma linha por RODADA (inclusive as puladas por cota/lock): sem FK e best-
    # effort, pra logar NUNCA derrubar a captura. Sem FK em cliente_id de propósito.
    _migrate("""
        CREATE TABLE IF NOT EXISTS dfe_consulta_log (
            id            BIGINT       AUTO_INCREMENT PRIMARY KEY,
            momento       DATETIME     NOT NULL,
            origem        VARCHAR(12)  NOT NULL,
            evento        VARCHAR(14)  NOT NULL,
            cliente_id    INT          NULL,
            cnpj          CHAR(14)     NULL,
            ult_nsu_env   BIGINT       NULL,
            c_stat        VARCHAR(6)   NULL,
            x_motivo      VARCHAR(300) NULL,
            ret_ult_nsu   BIGINT       NULL,
            ret_max_nsu   BIGINT       NULL,
            docs          INT          NOT NULL DEFAULT 0,
            notas         INT          NOT NULL DEFAULT 0,
            eventos       INT          NOT NULL DEFAULT 0,
            lote          INT          NULL,
            detalhe       VARCHAR(300) NULL,
            criado_em     TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
            KEY ix_log_momento (momento),
            KEY ix_log_cstat (c_stat),
            KEY ix_log_origem_evento (origem, evento)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    # ---- Captura de CT-e (fretes) — tabelas próprias + cursor isolado ----------
    # CT-e vem de OUTRO webservice (CTeDistribuicaoDFe), com sequência de NSU e
    # cota 656 próprias — por isso o cursor é dfe_nsu_cte, não uma coluna no
    # dfe_nsu (que serve o motor de NF-e em produção).
    # ESPELHO: migrations/add_cte_captura.py (mesmo DDL, para rodar à mão).
    # Ao mexer aqui, mexa lá também.
    #
    # cte_documentos: UNIQUE (chave_acesso, cliente_id) — o mesmo CT-e pode
    # interessar a dois clientes do escritório (transportadora + tomador); cada um
    # tem a sua linha e papel_cliente diz em que papel ele aparece.
    _migrate("""
        CREATE TABLE IF NOT EXISTS cte_documentos (
            id                INT AUTO_INCREMENT PRIMARY KEY,
            cliente_id        INT           NULL,
            grupo_id          INT           NULL,
            papel_cliente     VARCHAR(14)   NOT NULL DEFAULT 'tomador',
            chave_acesso      CHAR(44)      NOT NULL,
            modelo            VARCHAR(2)    NULL,
            num_cte           VARCHAR(20)   DEFAULT '',
            serie             VARCHAR(6)    DEFAULT '',
            data_emissao      DATE          NULL,
            dh_emissao        DATETIME      NULL,
            cfop              VARCHAR(10)   DEFAULT '',
            natureza_operacao VARCHAR(255)  DEFAULT '',
            tp_cte            VARCHAR(1)    NULL,
            tp_serv           VARCHAR(1)    NULL,
            modal             VARCHAR(2)    NULL,
            emit_cnpj         VARCHAR(18)   DEFAULT '',
            emit_nome         VARCHAR(255)  DEFAULT '',
            emit_uf           VARCHAR(2)    DEFAULT '',
            rem_cnpj          VARCHAR(18)   DEFAULT '',
            rem_nome          VARCHAR(255)  DEFAULT '',
            rem_uf            VARCHAR(2)    DEFAULT '',
            dest_cnpj         VARCHAR(18)   DEFAULT '',
            dest_nome         VARCHAR(255)  DEFAULT '',
            dest_uf           VARCHAR(2)    DEFAULT '',
            exped_cnpj        VARCHAR(18)   DEFAULT '',
            exped_nome        VARCHAR(255)  DEFAULT '',
            receb_cnpj        VARCHAR(18)   DEFAULT '',
            receb_nome        VARCHAR(255)  DEFAULT '',
            toma_cod          VARCHAR(1)    NULL,
            tomador_cnpj      VARCHAR(18)   DEFAULT '',
            tomador_nome      VARCHAR(255)  DEFAULT '',
            tomador_papel     VARCHAR(14)   DEFAULT '',
            uf_ini            VARCHAR(2)    DEFAULT '',
            mun_ini           VARCHAR(120)  DEFAULT '',
            uf_fim            VARCHAR(2)    DEFAULT '',
            mun_fim           VARCHAR(120)  DEFAULT '',
            valor_frete       DECIMAL(15,2) NOT NULL DEFAULT 0.00,
            valor_receber     DECIMAL(15,2) NOT NULL DEFAULT 0.00,
            valor_bc_icms     DECIMAL(15,2) NOT NULL DEFAULT 0.00,
            valor_icms        DECIMAL(15,2) NOT NULL DEFAULT 0.00,
            aliq_icms         DECIMAL(7,4)  NOT NULL DEFAULT 0.0000,
            cst_icms          VARCHAR(2)    DEFAULT '',
            valor_tot_trib    DECIMAL(15,2) NOT NULL DEFAULT 0.00,
            cancelado         TINYINT(1)    NOT NULL DEFAULT 0,
            protocolo         VARCHAR(20)   DEFAULT '',
            nsu               BIGINT        NULL,
            origem            ENUM('UPLOAD','DROPBOX','SEFAZ','Q-ROBO') NOT NULL DEFAULT 'SEFAZ',
            nome_arquivo      VARCHAR(500)  NOT NULL DEFAULT '',
            xml_raw           MEDIUMTEXT    NULL,
            xml_caminho       VARCHAR(300)  NULL,
            importado_em      TIMESTAMP     NOT NULL DEFAULT CURRENT_TIMESTAMP,
            atualizado_em     TIMESTAMP     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            UNIQUE KEY uk_cte_chave_cliente (chave_acesso, cliente_id),
            KEY ix_cte_cliente (cliente_id),
            KEY ix_cte_grupo (grupo_id),
            KEY ix_cte_chave (chave_acesso),
            KEY ix_cte_emit (emit_cnpj),
            KEY ix_cte_tomador (tomador_cnpj),
            KEY ix_cte_data (data_emissao),
            KEY ix_cte_origem (origem)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    # Acrescenta 'Q-ROBO' ao enum origem do cte_documentos (upload de CT-e via
    # Q-Robô — saída do emitente). ADITIVO: só adiciona um valor ao enum, não toca
    # em nenhuma linha existente. Guardado p/ ser idempotente (só altera se faltar).
    try:
        _enum_cte = execute_query(
            "SELECT COLUMN_TYPE t FROM INFORMATION_SCHEMA.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'cte_documentos' "
            "AND COLUMN_NAME = 'origem'",
            fetch=True, fetch_one=True,
        ) or {}
        if 'Q-ROBO' not in (_enum_cte.get('t') or ''):
            execute_query(
                "ALTER TABLE cte_documentos MODIFY origem "
                "ENUM('UPLOAD','DROPBOX','SEFAZ','Q-ROBO') NOT NULL DEFAULT 'SEFAZ'",
                fetch=False,
            )
    except Exception:
        pass

    # Incremental: índice em importado_em (par do idx_importado de nfe_importacoes).
    # A home conta "capturadas hoje" e o sparkline de 9 dias somando CT-e por
    # importado_em. Aditivo e idempotente.
    _idx_cte_imp_exists = execute_query(
        "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.STATISTICS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'cte_documentos' AND INDEX_NAME = 'ix_cte_importado'",
        fetch=True, fetch_one=True,
    ) or {}
    if _idx_cte_imp_exists.get('cnt', 0) == 0:
        execute_query(
            "ALTER TABLE cte_documentos ADD INDEX ix_cte_importado (importado_em)",
            fetch=False,
        )

    # NF-e transportadas pelo CT-e (infCTeNorm/infDoc/infNFe e o infNF antigo).
    _migrate("""
        CREATE TABLE IF NOT EXISTS cte_nfe (
            id         INT AUTO_INCREMENT PRIMARY KEY,
            cte_id     INT           NOT NULL,
            chave_nfe  CHAR(44)      NULL,
            num_nota   VARCHAR(20)   DEFAULT '',
            serie      VARCHAR(6)    DEFAULT '',
            valor      DECIMAL(15,2) NULL,
            criado_em  TIMESTAMP     NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE KEY uk_cte_nfe (cte_id, chave_nfe),
            KEY ix_ctenfe_chave (chave_nfe),
            CONSTRAINT fk_ctenfe_cte FOREIGN KEY (cte_id)
                REFERENCES cte_documentos(id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    # Cursor/cota do CTeDistribuicaoDFe — cópia fiel do dfe_nsu, tabela separada.
    _migrate("""
        CREATE TABLE IF NOT EXISTS dfe_nsu_cte (
            id                INT AUTO_INCREMENT PRIMARY KEY,
            cliente_id        INT           NOT NULL,
            cnpj              VARCHAR(14)   NOT NULL,
            ult_nsu           BIGINT        NOT NULL DEFAULT 0,
            max_nsu           BIGINT        NOT NULL DEFAULT 0,
            ult_consulta      DATETIME      NULL,
            proximo_permitido DATETIME      NULL,
            ult_status        VARCHAR(255)  NULL,
            atualizado_em     TIMESTAMP     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            UNIQUE KEY uq_nsucte_cliente (cliente_id),
            KEY ix_nsucte_cnpj (cnpj),
            CONSTRAINT fk_dfensucte_cliente FOREIGN KEY (cliente_id)
                REFERENCES clientes(id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    # servico em dfe_consulta_log: 'nfe' (default; preserva o histórico) | 'cte'.
    try:
        _srv = execute_query(
            "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'dfe_consulta_log' "
            "AND COLUMN_NAME = 'servico'",
            fetch=True, fetch_one=True,
        ) or {}
        if _srv.get('cnt', 0) == 0:
            execute_query(
                "ALTER TABLE dfe_consulta_log ADD COLUMN servico "
                "VARCHAR(4) NOT NULL DEFAULT 'nfe'",
                fetch=False,
            )
    except Exception:
        pass

    # Incremental: índice (cliente_id, momento) em dfe_consulta_log. O Status
    # SEFAZ (capturas travadas, "quando cada empresa foi capturada", histórico
    # por empresa) agrega o log POR EMPRESA — ~120k linhas/30 dias e só havia
    # índice por momento/c_stat/(origem,evento): cada empresa virava full scan
    # (a tela levava 26 s em 06/09/2026). Aditivo e idempotente; espelha
    # migrations/add_idx_log_cliente.py.
    _idx_log_cli = execute_query(
        "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.STATISTICS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'dfe_consulta_log' "
        "AND INDEX_NAME = 'ix_log_cliente_momento'",
        fetch=True, fetch_one=True,
    ) or {}
    if _idx_log_cli.get('cnt', 0) == 0:
        execute_query(
            "ALTER TABLE dfe_consulta_log ADD INDEX ix_log_cliente_momento (cliente_id, momento)",
            fetch=False,
        )

    # ---- Q-Robô: config por posto + Portal do Instalador (auditoria) ----------
    # A robo_config nasceu em migrations/add_robo_config.py (Fase 1 do Q-Robô).
    # Repetida aqui como IF NOT EXISTS para que um banco novo suba completo: sem
    # ela, o ALTER de autoria logo abaixo abortaria o boot.
    _migrate("""
        CREATE TABLE IF NOT EXISTS robo_config (
            id                  INT AUTO_INCREMENT PRIMARY KEY,
            cliente_id          INT NOT NULL,
            data_inicio_captura DATE NULL,
            robo_token          VARCHAR(64) NULL,
            robo_reset_seq      INT NOT NULL DEFAULT 0,
            ativo               TINYINT(1) NOT NULL DEFAULT 1,
            robo_ultimo_contato DATETIME NULL,
            criado_em           TIMESTAMP NULL DEFAULT CURRENT_TIMESTAMP,
            atualizado_em       TIMESTAMP NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            UNIQUE KEY uk_robo_cliente (cliente_id),
            UNIQUE KEY uk_robo_token (robo_token),
            CONSTRAINT fk_robo_cliente FOREIGN KEY (cliente_id)
                REFERENCES clientes(id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    # Trilha append-only do Portal do Instalador: cada chave gerada/regerada e
    # cada download do .exe. SEM foreign key de propósito — excluir cliente ou
    # usuário não pode apagar a auditoria. Guarda SNAPSHOT de nome/número/razão
    # (histórico tem que continuar legível) e só o PREFIXO do token.
    _migrate("""
        CREATE TABLE IF NOT EXISTS qrobo_auditoria (
            id                INT AUTO_INCREMENT PRIMARY KEY,
            acao              ENUM('CHAVE_GERADA','CHAVE_REGERADA','DOWNLOAD_INSTALADOR') NOT NULL,
            origem            ENUM('PORTAL','ADMIN') NOT NULL DEFAULT 'PORTAL',
            usuario_id        INT           NULL,
            usuario_nome      VARCHAR(150)  NOT NULL,
            cliente_id        INT           NULL,
            numero_cliente    VARCHAR(20)   NULL,
            razao_social      VARCHAR(255)  NULL,
            token_prefixo     VARCHAR(12)   NULL,
            instalador_versao VARCHAR(20)   NULL,
            ip                VARCHAR(45)   NULL,
            user_agent        VARCHAR(255)  NULL,
            criado_em         DATETIME      NOT NULL DEFAULT CURRENT_TIMESTAMP,
            KEY idx_qra_usuario (usuario_id, criado_em),
            KEY idx_qra_cliente (cliente_id, criado_em),
            KEY idx_qra_acao    (acao, criado_em)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    # Autoria da chave VIGENTE (a trilha completa fica em qrobo_auditoria).
    # Aditivas e NULL/DEFAULT: as linhas existentes seguem válidas.
    for _col, _defn in [
        ('token_gerado_em',  'DATETIME NULL'),
        ('token_gerado_por', 'INT NULL'),
        ('token_versao',     'INT NOT NULL DEFAULT 1'),
    ]:
        _ex = execute_query(
            "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'robo_config' "
            "AND COLUMN_NAME = %s",
            (_col,), fetch=True, fetch_one=True,
        ) or {}
        if _ex.get('cnt', 0) == 0:
            _migrate(f"ALTER TABLE robo_config ADD COLUMN {_col} {_defn}")

    # Vigia de CNPJ (22/09/2026): uma linha por CNPJ vigiado; ver utils/cnpj_vigia.py.
    _migrate("""
        CREATE TABLE IF NOT EXISTS cnpj_vigia (
            id                 INT AUTO_INCREMENT PRIMARY KEY,
            cnpj               VARCHAR(14)  NOT NULL,
            cliente_id         INT          NULL,
            pedido_por         INT          NULL,
            pedido_por_nome    VARCHAR(150) NULL,
            pedido_em          DATETIME     NULL,
            foto_json          TEXT         NULL,
            foto_hash          VARCHAR(64)  NULL,
            foto_fonte         VARCHAR(20)  NULL,
            status             VARCHAR(12)  NOT NULL DEFAULT 'vigiando',
            consultas          INT          NOT NULL DEFAULT 0,
            ultima_consulta_em DATETIME     NULL,
            proxima_em         DATETIME     NULL,
            mudou_em           DATETIME     NULL,
            novo_json          MEDIUMTEXT   NULL,
            diff_json          TEXT         NULL,
            aplicado_em        DATETIME     NULL,
            erro_ultimo        VARCHAR(255) NULL,
            UNIQUE KEY uk_vigia_cnpj (cnpj),
            KEY idx_vigia_status (status, proxima_em),
            KEY idx_vigia_cliente (cliente_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    # Ramo de atividade por tipo de pessoa e por segmento (10/10/2026, pedido do
    # Anderson). PF é empresário, produtor rural ou locador — nunca posto de
    # gasolina. Todo ramo de empresa cai num segmento (Comércio, Prestação de
    # Serviços, Locação, Indústria): a empresa conta como "de Comércio" porque
    # o ramo dela é. Medido antes: 56 postos e 25 distribuidoras sem o ramo
    # "Comércio" marcado, 24 transportadoras sem "Serviços" — a contagem por
    # ramo genérico saía errada.
    def _tem_coluna(col):
        r = execute_query(
            "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'ramos_atividade' "
            "AND COLUMN_NAME = %s", (col,), fetch=True, fetch_one=True) or {}
        return r.get('cnt', 0) > 0

    if not _tem_coluna('tipo_pessoa'):
        _migrate("ALTER TABLE ramos_atividade ADD COLUMN tipo_pessoa ENUM('PJ','PF') NOT NULL DEFAULT 'PJ' AFTER nome")
    if not _tem_coluna('segmento'):
        _migrate("ALTER TABLE ramos_atividade ADD COLUMN segmento "
                 "ENUM('COMERCIO','SERVICOS','LOCACAO','INDUSTRIA') NULL AFTER tipo_pessoa")
        _migrate("UPDATE ramos_atividade SET nome = TRIM(nome) WHERE CHAR_LENGTH(nome) <> CHAR_LENGTH(TRIM(nome))")
        _migrate("UPDATE ramos_atividade SET tipo_pessoa = 'PF', segmento = NULL WHERE nome = 'Empresário'")
        for _seg, _nomes in (
                ('COMERCIO', ('Comércio', 'Posto de Gasolina', 'Loja de Conveniencia', 'Distribuidora',
                              'Farmácia', 'Gás Liquefeito de Petróleo', 'Restaurante')),
                ('SERVICOS', ('Serviços', 'Lava Rápido', 'Transportadoras', 'Construção Civil', 'Consultoria',
                              'Contabilidade', 'Tecnologia', 'Terceirização')),
                ('LOCACAO', ('Administradora de Bens',)),
                ('INDUSTRIA', ('Indústria',))):
            _migrate("UPDATE ramos_atividade SET segmento = '%s' WHERE tipo_pessoa = 'PJ' AND nome IN (%s)"
                     % (_seg, ', '.join("'%s'" % n for n in _nomes)))
        # O ramo genérico vira "em geral" dentro do próprio segmento: quem só
        # tinha "Comércio" continua contando como Comércio.
        _migrate("UPDATE ramos_atividade SET nome = 'Comércio em geral' WHERE nome = 'Comércio'")
        _migrate("UPDATE ramos_atividade SET nome = 'Serviços em geral' WHERE nome = 'Serviços'")
        for _nome in ('Produtor Rural', 'Locador de Imóveis'):
            _migrate("INSERT INTO ramos_atividade (nome, tipo_pessoa, situacao) "
                     "SELECT '%s', 'PF', 'ATIVO' FROM DUAL "
                     "WHERE NOT EXISTS (SELECT 1 FROM ramos_atividade WHERE nome = '%s')" % (_nome, _nome))

    # Login seguro (10/11/2026): ultimo login/IP, liberacao sem codigo pelo admin
    # e os codigos enviados por e-mail (so o hash). Ver utils/login_seguro.py.
    for _col, _defn in [
        ('ultimo_login',       'DATETIME NULL'),
        ('ultimo_ip',          'VARCHAR(45) NULL'),
        ('login_liberado_ate', 'DATETIME NULL'),
    ]:
        _ex = execute_query(
            "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'usuarios' AND COLUMN_NAME = %s",
            (_col,), fetch=True, fetch_one=True) or {}
        if _ex.get('cnt', 0) == 0:
            _migrate(f"ALTER TABLE usuarios ADD COLUMN {_col} {_defn}")
    _migrate("""
        CREATE TABLE IF NOT EXISTS login_codigos (
            id          INT AUTO_INCREMENT PRIMARY KEY,
            usuario_id  INT          NOT NULL,
            codigo_hash CHAR(64)     NOT NULL,
            criado_em   DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
            expira_em   DATETIME     NOT NULL,
            usado_em    DATETIME     NULL,
            motivo      VARCHAR(20)  NULL,
            tentativas  INT          NOT NULL DEFAULT 0,
            ip          VARCHAR(45)  NULL,
            user_agent  VARCHAR(255) NULL,
            KEY idx_lc_usuario (usuario_id, usado_em)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """, fetch=False)

    # 17/11/2026 (Atendimento): quem pediu encerra o chamado dizendo se o suporte resolveu ou
    # se foi de outro jeito, e o suporte dá o AVAL (Anderson: "pode ser que eu tenha resolvido
    # e selecionaram errado"). aval_em vazio com concluido_por = quem pediu = esperando o aval.
    # A tabela nasce em migrations/atendimento_15_11.py; aqui só as colunas, se ela existir.
    _t = execute_query("SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_SCHEMA = DATABASE() "
                       "AND TABLE_NAME = 'atend_chamados'", fetch=True, fetch_one=True) or {}
    if _t.get('cnt', 0):
        for _col_name, _col_def in [('aval_por', 'INT NULL'), ('aval_em', 'DATETIME NULL')]:
            _c = execute_query(
                "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
                "AND TABLE_NAME = 'atend_chamados' AND COLUMN_NAME = %s", (_col_name,), fetch=True, fetch_one=True) or {}
            if _c.get('cnt', 0) == 0:
                _migrate(f"ALTER TABLE atend_chamados ADD COLUMN {_col_name} {_col_def}")

    # NFS-e: nº do recibo de papel (RPS do talão) que a nota substitui — 17/11/2026
    _t = execute_query("SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_SCHEMA = DATABASE() "
                       "AND TABLE_NAME = 'nfse_emitidas'", fetch=True, fetch_one=True) or {}
    if _t.get('cnt', 0):
        _c = execute_query(
            "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
            "AND TABLE_NAME = 'nfse_emitidas' AND COLUMN_NAME = 'recibo_numero'", fetch=True, fetch_one=True) or {}
        if _c.get('cnt', 0) == 0:
            _migrate("ALTER TABLE nfse_emitidas ADD COLUMN recibo_numero VARCHAR(20) NULL AFTER descricao")

    # Lançamentos (17/11/2026): quem solicita escolhe boleto + nota ou só boleto (com_nota: NULL = o que o
    # serviço manda) e a comissão que pede (PADRAO / PCT / FIXO / SEM + valor); quem aprova confirma ou ajusta.
    _t = execute_query("SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_SCHEMA = DATABASE() "
                       "AND TABLE_NAME = 'fin_lancamentos'", fetch=True, fetch_one=True) or {}
    if _t.get('cnt', 0):
        for _col_name, _col_def in [('com_nota', 'TINYINT(1) NULL'), ('comissao_pedida_tipo', 'VARCHAR(8) NULL'),
                                    ('comissao_pedida_valor', 'DECIMAL(12,2) NULL'),
                                    ('lancado_pelo_admin', 'INT NULL'),      # 18/11/2026: "lançado pelo administrador"
                                    # 18/11/2026: serviço parcelado ("1500,00... dividir em 2 ou 3 parcelas")
                                    ('parcelas', 'TINYINT NULL'), ('parcela', 'TINYINT NULL'), ('parcela_grupo', 'INT NULL'),
                                    ('parcelas_datas', 'VARCHAR(400) NULL'),      # as datas/meses escolhidos no pedido
                                    # 19/11/2026: 13º em boletos próprios, pedido de dentro do contrato de honorários
                                    ('contrato_id', 'INT NULL'), ('decimo_ano', 'SMALLINT NULL'),
                                    # 19/11/2026: desconto lançado pela equipe (origem DESCONTO): sobre qual lançamento e sobre o quê
                                    ('desc_lancamento_id', 'INT NULL'), ('desc_sobre', "VARCHAR(8) NULL COMMENT 'SERVICO|MENSAL'"),
                                    # 19/11/2026: "Quem paga" — outra empresa paga o serviço desta (boleto e nota em nome dela)
                                    ('pagador_cliente_id', 'INT NULL')]:
            _c = execute_query(
                "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
                "AND TABLE_NAME = 'fin_lancamentos' AND COLUMN_NAME = %s", (_col_name,), fetch=True, fetch_one=True) or {}
            if _c.get('cnt', 0) == 0:
                _migrate(f"ALTER TABLE fin_lancamentos ADD COLUMN {_col_name} {_col_def}")
    # 11/12/2026 — Anderson: "No lançamento não tem como lançar duas coisas?": um pedido pode levar mais de um serviço.
    # Cada serviço é uma linha aqui (nome, valor); o lançamento guarda o total e o 1º serviço. Pedido de um serviço só
    # não tem linha nenhuma (fica como sempre foi).
    _migrate("""CREATE TABLE IF NOT EXISTS fin_lancamento_itens (
        id INT AUTO_INCREMENT PRIMARY KEY,
        lancamento_id INT NOT NULL,
        servico_id INT NOT NULL,
        descricao VARCHAR(200) NULL,
        valor DECIMAL(12,2) NOT NULL,
        ordem TINYINT NOT NULL DEFAULT 1,
        criado_em DATETIME DEFAULT CURRENT_TIMESTAMP,
        INDEX idx_lanc (lancamento_id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""")
    # 11/12/2026: na_nota = decisão de quem aprova, linha a linha (NULL segue o pedido; 0 = fica fora da nota, só no boleto)
    try:
        if (execute_query("SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
                          "AND TABLE_NAME = 'fin_lancamento_itens' AND COLUMN_NAME = 'na_nota'", fetch=True, fetch_one=True) or {}).get('cnt', 0) == 0:
            execute_query("ALTER TABLE fin_lancamento_itens ADD COLUMN na_nota TINYINT(1) NULL", fetch=False)
    except Exception:
        pass

    # 25/11/2026: ABERTURA DE EMPRESA — a empresa nova nasce como avulso ligado ao CPF de quem pediu (orçamento PF +
    # "Abertura de empresa"); cpf_cnpj leva a chave provisória ABERT-<pf>-<n> até "Saiu o CNPJ" (abertura_concluida_em).
    for _col_name, _col_def in [('abertura_de_pf_id', 'INT NULL'), ('abertura_em', 'DATETIME NULL'),
                                ('abertura_por', 'INT NULL'), ('abertura_concluida_em', 'DATETIME NULL')]:
        _c = execute_query(
            "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
            "AND TABLE_NAME = 'clientes' AND COLUMN_NAME = %s", (_col_name,), fetch=True, fetch_one=True) or {}
        if _c.get('cnt', 0) == 0:
            _migrate(f"ALTER TABLE clientes ADD COLUMN {_col_name} {_col_def}")
    # 19/11/2026: 13º em boletos próprios — a parcela é uma 2ª linha da empresa no lote (tipo DECIMO), boleto separado
    _t = execute_query("SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_SCHEMA = DATABASE() "
                       "AND TABLE_NAME = 'fin_lote_itens'", fetch=True, fetch_one=True) or {}
    if _t.get('cnt', 0):
        _c = execute_query("SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
                           "AND TABLE_NAME = 'fin_lote_itens' AND COLUMN_NAME = 'tipo'", fetch=True, fetch_one=True) or {}
        if _c.get('cnt', 0) == 0:
            _migrate("ALTER TABLE fin_lote_itens ADD COLUMN tipo VARCHAR(8) NOT NULL DEFAULT 'MENSAL' COMMENT 'MENSAL|DECIMO' AFTER cliente_id")
        _i = execute_query("SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.STATISTICS WHERE TABLE_SCHEMA = DATABASE() "
                           "AND TABLE_NAME = 'fin_lote_itens' AND INDEX_NAME = 'uq_li_lote_cliente_tipo'", fetch=True, fetch_one=True) or {}
        if _i.get('cnt', 0) == 0:
            _migrate("ALTER TABLE fin_lote_itens DROP INDEX uq_li_lote_cliente, ADD UNIQUE KEY uq_li_lote_cliente_tipo (lote_id, cliente_id, tipo)")
    # 26/11/2026: trava do lote no banco (fin_lotes_mensais.rodando_*) e reserva da linha (fin_lote_itens.reserva) antes do
    # 1º lote de honorários pelo app — ver utils/lote_mensal.py e FinLoteMensal.reservar
    for _tab, _col, _def in (('fin_lotes_mensais', 'rodando_desde', 'DATETIME NULL'), ('fin_lotes_mensais', 'rodando_por', 'INT NULL'),
                             ('fin_lotes_mensais', 'rodando_token', 'VARCHAR(36) NULL'), ('fin_lote_itens', 'reserva', 'VARCHAR(36) NULL')):
        _t = execute_query("SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s",
                           (_tab,), fetch=True, fetch_one=True) or {}
        if _t.get('cnt', 0):
            _c = execute_query("SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
                               "AND TABLE_NAME = %s AND COLUMN_NAME = %s", (_tab, _col), fetch=True, fetch_one=True) or {}
            if _c.get('cnt', 0) == 0:
                _migrate(f"ALTER TABLE {_tab} ADD COLUMN {_col} {_def}")
    # 27/11/2026: todo e-mail a CLIENTE sai com cópia oculta para o app@ e com o link "Este e-mail é da Qualicontax?" (/v/<código>):
    # a linha de email_envios guarda a cópia, o código do link, o documento de origem e a confirmação pelo cliente — ver utils/email_envio.py
    _t = execute_query("SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'email_envios'",
                       fetch=True, fetch_one=True) or {}
    if _t.get('cnt', 0):
        for _col, _def in (('copia', "VARCHAR(120) NULL COMMENT 'cópia oculta (caixa do sistema)'"), ('token', 'VARCHAR(40) NULL'),
                           ('referencia_tipo', "VARCHAR(20) NULL COMMENT 'boleto|grupo|orcamento|contrato|acordo'"), ('referencia_id', 'INT NULL'),
                           ('aberto_em', 'DATETIME NULL'), ('codigo', "VARCHAR(64) NULL COMMENT 'sha256 do código de 6 dígitos'"),
                           ('codigo_em', 'DATETIME NULL'), ('codigo_envios', 'TINYINT NOT NULL DEFAULT 0'),
                           ('codigo_tentativas', 'TINYINT NOT NULL DEFAULT 0'), ('confirmado_em', 'DATETIME NULL')):
            _c = execute_query("SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
                               "AND TABLE_NAME = 'email_envios' AND COLUMN_NAME = %s", (_col,), fetch=True, fetch_one=True) or {}
            if _c.get('cnt', 0) == 0:
                _migrate(f"ALTER TABLE email_envios ADD COLUMN {_col} {_def}")
        _i = execute_query("SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.STATISTICS WHERE TABLE_SCHEMA = DATABASE() "
                           "AND TABLE_NAME = 'email_envios' AND INDEX_NAME = 'uq_email_envios_token'", fetch=True, fetch_one=True) or {}
        if _i.get('cnt', 0) == 0:
            _migrate("ALTER TABLE email_envios ADD UNIQUE KEY uq_email_envios_token (token)")
    # 19/11/2026: desconto mensal no contrato de honorários (fixo ou %), com motivo e validade
    _t = execute_query("SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_SCHEMA = DATABASE() "
                       "AND TABLE_NAME = 'fin_contratos'", fetch=True, fetch_one=True) or {}
    if _t.get('cnt', 0):
        for _col_name, _col_def in [('desconto_tipo', "VARCHAR(4) NULL COMMENT 'FIXO|PCT'"), ('desconto_valor', 'DECIMAL(12,2) NULL'),
                                    ('desconto_motivo', 'VARCHAR(200) NULL'), ('desconto_ate', 'DATE NULL')]:
            _c = execute_query(
                "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
                "AND TABLE_NAME = 'fin_contratos' AND COLUMN_NAME = %s", (_col_name,), fetch=True, fetch_one=True) or {}
            if _c.get('cnt', 0) == 0:
                _migrate(f"ALTER TABLE fin_contratos ADD COLUMN {_col_name} {_col_def}")

    # 19/11/2026 — em que conta do DRE cai o salário, a ajuda de custo e a comissão de cada pessoa (utils/usuario_dre.py)
    _migrate("""CREATE TABLE IF NOT EXISTS fin_usuario_dre (
        usuario_id INT NOT NULL,
        papel VARCHAR(12) NOT NULL,
        categoria_id INT NULL,
        atualizado_por INT NULL,
        atualizado_em DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        PRIMARY KEY (usuario_id, papel)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""")

    # Comissões (17/11/2026, etapa 3): a chave Pix de quem recebe comissão (o pedido de pagamento mostra o Pix
    # copia e cola) e a comissão padrão de cada serviço do catálogo (PCT / FIXO / SEM + valor).
    for _tab, _cols in (('usuarios', [('pix_tipo', 'VARCHAR(10) NULL'), ('pix_chave', 'VARCHAR(120) NULL')]),
                        ('nfse_servicos', [('comissao_tipo', 'VARCHAR(8) NULL'), ('comissao_valor', 'DECIMAL(12,2) NULL')]),
                        # 18/11/2026: o BANCO PADRÃO da cobrança (Honorários: "teremos o Banco Padrão e poderemos decidir
                        # emitir por outro caso necessário")
                        ('fin_cobranca_contas', [('padrao', 'TINYINT(1) NOT NULL DEFAULT 0')])):
        _t = execute_query("SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_SCHEMA = DATABASE() "
                           "AND TABLE_NAME = %s", (_tab,), fetch=True, fetch_one=True) or {}
        if not _t.get('cnt', 0):
            continue
        for _col_name, _col_def in _cols:
            _c = execute_query(
                "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
                "AND TABLE_NAME = %s AND COLUMN_NAME = %s", (_tab, _col_name), fetch=True, fetch_one=True) or {}
            if _c.get('cnt', 0) == 0:
                _migrate(f"ALTER TABLE {_tab} ADD COLUMN {_col_name} {_col_def}")

    # 18/11/2026: escolhas SÓ DESTA competência na tela Honorários (banco e nota de uma empresa num mês);
    # a regra fica no contrato (fin_contratos.banco_boleto e gerar_nfse). NULL = segue a regra.
    _migrate("""
        CREATE TABLE IF NOT EXISTS fin_honorarios_escolhas (
            id INT AUTO_INCREMENT PRIMARY KEY,
            empresa_id INT NOT NULL,
            competencia DATE NOT NULL,
            cliente_id INT NOT NULL,
            conta_cobranca_id INT NULL,
            gerar_nfse TINYINT(1) NULL,
            usuario_id INT NULL,
            atualizado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            UNIQUE KEY uk_hon_esc (empresa_id, competencia, cliente_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    # 25/11/2026 — "Alterar as marcadas" (Honorários): vencimento e honorários SÓ DESTA cobrança
    for _col_name, _col_def in [('vencimento', 'DATE NULL'), ('valor_honorarios', 'DECIMAL(12,2) NULL')]:
        _c = execute_query(
            "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
            "AND TABLE_NAME = 'fin_honorarios_escolhas' AND COLUMN_NAME = %s", (_col_name,), fetch=True, fetch_one=True) or {}
        if _c.get('cnt', 0) == 0:
            _migrate(f"ALTER TABLE fin_honorarios_escolhas ADD COLUMN {_col_name} {_col_def}")

    # 25/11/2026 — pagamento em dobro do mesmo boleto (B2t pagou a 1/2 por Pix e pelo código de barras):
    # o crédito a mais NÃO dá baixa em outra parcela; fica aqui até alguém decidir (adiantamento ou devolver).
    _migrate("""
        CREATE TABLE IF NOT EXISTS fin_pagamentos_duplicados (
            id INT AUTO_INCREMENT PRIMARY KEY,
            empresa_id INT NOT NULL,
            lancamento_id INT NOT NULL,
            boleto_id INT NULL,
            titulo_id INT NULL,
            cliente_id INT NULL,
            valor DECIMAL(12,2) NOT NULL,
            situacao VARCHAR(20) NOT NULL DEFAULT 'A_DECIDIR',
            obs VARCHAR(255) NULL,
            decidido_por INT NULL,
            decidido_em DATETIME NULL,
            criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE KEY uk_dup_lanc (lancamento_id),
            KEY idx_dup_boleto (boleto_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)

    # 26/11/2026 — ACORDOS de dívida (Cobranças › Acordos; desenho e termo aprovados pelo Anderson). O acordo junta
    # títulos em aberto (e valores fora do sistema), dá desconto (sem juros nunca) e divide em parcelas; ativo, os
    # títulos velhos ficam cancelados com fin_titulos.acordo_id ("renegociados") e nascem os títulos das parcelas.
    _migrate("""
        CREATE TABLE IF NOT EXISTS fin_acordos (
            id INT AUTO_INCREMENT PRIMARY KEY,
            numero VARCHAR(12) NOT NULL,
            empresa_id INT NOT NULL,
            cliente_id INT NOT NULL,
            situacao VARCHAR(16) NOT NULL DEFAULT 'FALTA_ENVIAR',
            divida DECIMAL(12,2) NOT NULL,
            desconto DECIMAL(12,2) NOT NULL DEFAULT 0,
            motivo_desconto VARCHAR(200) NULL,
            total DECIMAL(12,2) NOT NULL,
            entrada DECIMAL(12,2) NULL,
            entrada_venc DATE NULL,
            parcelas INT NOT NULL,
            valor_parcela DECIMAL(12,2) NOT NULL,
            dia INT NOT NULL,
            inicio DATE NOT NULL,
            forma VARCHAR(10) NOT NULL,
            rompe VARCHAR(12) NOT NULL,
            conta_cobranca_id INT NULL,
            assinatura VARCHAR(10) NOT NULL,
            assina_nome VARCHAR(150) NULL, assina_cpf VARCHAR(20) NULL, assina_cargo VARCHAR(80) NULL,
            assina_email VARCHAR(150) NULL, assina_celular VARCHAR(30) NULL,
            qc_nome VARCHAR(150) NULL, qc_cpf VARCHAR(20) NULL, qc_cargo VARCHAR(80) NULL,
            prest_contrato_id INT NULL,
            criado_por INT NULL,
            criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            ativado_em DATETIME NULL,
            encerrado_em DATETIME NULL,
            encerrado_motivo VARCHAR(255) NULL,
            UNIQUE KEY uk_acordo_numero (numero),
            KEY idx_acordo_cliente (cliente_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    _migrate("""
        CREATE TABLE IF NOT EXISTS fin_acordo_titulos (
            id INT AUTO_INCREMENT PRIMARY KEY,
            acordo_id INT NOT NULL,
            titulo_id INT NULL,
            descricao VARCHAR(200) NOT NULL,
            vencimento DATE NULL,
            valor DECIMAL(12,2) NOT NULL,
            KEY idx_acordo_tit (acordo_id), KEY idx_acordo_tit_titulo (titulo_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    _migrate("""
        CREATE TABLE IF NOT EXISTS fin_acordo_parcelas (
            id INT AUTO_INCREMENT PRIMARY KEY,
            acordo_id INT NOT NULL,
            n INT NOT NULL,
            vencimento DATE NOT NULL,
            valor DECIMAL(12,2) NOT NULL,
            entrada TINYINT(1) NOT NULL DEFAULT 0,
            titulo_id INT NULL,
            UNIQUE KEY uk_acordo_parcela (acordo_id, n), KEY idx_acordo_parc_titulo (titulo_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    _migrate("""
        CREATE TABLE IF NOT EXISTS fin_acordo_eventos (
            id INT AUTO_INCREMENT PRIMARY KEY,
            acordo_id INT NOT NULL,
            usuario_id INT NULL,
            texto VARCHAR(255) NOT NULL,
            sub VARCHAR(255) NULL,
            ico VARCHAR(40) NULL,
            criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            KEY idx_acordo_ev (acordo_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    _c = execute_query(
        "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
        "AND TABLE_NAME = 'fin_titulos' AND COLUMN_NAME = 'acordo_id'", fetch=True, fetch_one=True) or {}
    if _c.get('cnt', 0) == 0:
        _migrate("ALTER TABLE fin_titulos ADD COLUMN acordo_id INT NULL, ADD KEY idx_titulo_acordo (acordo_id)")
    # 26/11/2026 — Acordo, etapa 3: a parcela "junto com o honorário" vai no boleto do mês; titulo_id passa a ser o título
    # desse boleto e titulo_proprio_id guarda o título da parcela (que sai da cobrança, absorvido).
    _c = execute_query(
        "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
        "AND TABLE_NAME = 'fin_acordo_parcelas' AND COLUMN_NAME = 'titulo_proprio_id'", fetch=True, fetch_one=True) or {}
    if _c.get('cnt', 0) == 0:
        _migrate("ALTER TABLE fin_acordo_parcelas ADD COLUMN titulo_proprio_id INT NULL, ADD KEY idx_acordo_parc_proprio (titulo_proprio_id)")
    # 26/11/2026 — Acordo, etapa 2: o termo assinado por link e código (mesmo caminho do contrato, tabela própria).
    _migrate("""
        CREATE TABLE IF NOT EXISTS fin_acordo_assinantes (
            id INT AUTO_INCREMENT PRIMARY KEY,
            acordo_id INT NOT NULL,
            papel VARCHAR(10) NOT NULL,
            nome VARCHAR(150) NOT NULL, cpf VARCHAR(20) NULL, cargo VARCHAR(80) NULL,
            email VARCHAR(150) NULL, celular VARCHAR(30) NULL,
            token VARCHAR(64) NOT NULL,
            codigo_hash CHAR(64) NULL, codigo_enviado_em DATETIME NULL, codigo_tentativas INT NOT NULL DEFAULT 0,
            aviso_enviado_em DATETIME NULL,
            assinado_em DATETIME NULL, assinado_nome VARCHAR(150) NULL, assinado_cpf VARCHAR(20) NULL,
            assinado_ip VARCHAR(64) NULL, assinado_agente VARCHAR(255) NULL, assinado_hash CHAR(64) NULL,
            UNIQUE KEY uk_acordo_ass_token (token), KEY idx_acordo_ass (acordo_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    _c = execute_query(
        "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
        "AND TABLE_NAME = 'fin_acordos' AND COLUMN_NAME = 'pdf_sha256'", fetch=True, fetch_one=True) or {}
    if _c.get('cnt', 0) == 0:
        _migrate("ALTER TABLE fin_acordos ADD COLUMN pdf_sha256 CHAR(64) NULL, ADD COLUMN enviado_em DATETIME NULL, "
                 "ADD COLUMN pdf_path VARCHAR(400) NULL")

    # 27/11/2026 — e-mail de AGRADECIMENTO quando o cliente paga (utils/pagamento_agradecimento.py). Uma linha por
    # título: o UNIQUE garante um agradecimento só, mesmo com vários processos; 'pular' = a equipe escolheu não mandar.
    _migrate("""
        CREATE TABLE IF NOT EXISTS fin_agradecimentos (
            id INT AUTO_INCREMENT PRIMARY KEY,
            titulo_id INT NOT NULL,
            situacao VARCHAR(12) NOT NULL,
            para VARCHAR(255) NULL,
            erro VARCHAR(255) NULL,
            usuario_id INT NULL,
            criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE KEY uk_agr_titulo (titulo_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)

    # 16/12/2026: FICHA DE ADMISSÃO pelo link da empresa (DP › Admissões). Ver utils/dp_admissoes.py.
    # dp_admissao_links: um link fixo por empresa (/a/<token>), sem senha; o token identifica a empresa.
    # dp_admissoes: a ficha (dados do funcionário e de quem enviou); dp_admissao_docs: um arquivo por linha
    # (o arquivo mora no Dropbox, em EMPRESAS/{nº - razão}/DP/ADMISSOES/{funcionário}); dp_admissao_eventos: a trilha.
    _migrate("""
        CREATE TABLE IF NOT EXISTS dp_admissao_links (
            id INT AUTO_INCREMENT PRIMARY KEY,
            cliente_id INT NOT NULL,
            token VARCHAR(48) NOT NULL,
            ativo TINYINT(1) NOT NULL DEFAULT 1,
            criado_por INT NULL,
            criado_em DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            acessos INT NOT NULL DEFAULT 0,
            ultimo_acesso_em DATETIME NULL,
            UNIQUE KEY uk_adml_token (token),
            KEY idx_adml_cliente (cliente_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    _migrate("""
        CREATE TABLE IF NOT EXISTS dp_admissoes (
            id INT AUTO_INCREMENT PRIMARY KEY,
            cliente_id INT NOT NULL,
            link_id INT NULL,
            origem VARCHAR(8) NOT NULL DEFAULT 'link',
            funcionario_nome VARCHAR(150) NOT NULL,
            data_admissao DATE NULL,
            cargo VARCHAR(120) NULL,
            salario DECIMAL(12,2) NULL,
            periculosidade TINYINT(1) NULL,
            escala_entrada VARCHAR(5) NULL,
            escala_saida VARCHAR(5) NULL,
            escala_dias VARCHAR(40) NULL,
            enviado_nome VARCHAR(120) NULL,
            enviado_whats VARCHAR(30) NULL,
            enviado_email VARCHAR(150) NULL,
            situacao VARCHAR(12) NOT NULL DEFAULT 'aberta',
            responsavel_id INT NULL,
            visto_em DATETIME NULL,
            cobrado_em DATETIME NULL,
            cobrado_por INT NULL,
            registrada_em DATETIME NULL,
            registrada_por INT NULL,
            cancelada_em DATETIME NULL,
            cancelada_por INT NULL,
            cancelada_motivo VARCHAR(255) NULL,
            observacao TEXT NULL,
            pasta_dropbox VARCHAR(400) NULL,
            criado_por INT NULL,
            criado_em DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            atualizado_em DATETIME NULL ON UPDATE CURRENT_TIMESTAMP,
            KEY idx_adm_cliente (cliente_id),
            KEY idx_adm_sit (situacao, criado_em)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    _migrate("""
        CREATE TABLE IF NOT EXISTS dp_admissao_docs (
            id INT AUTO_INCREMENT PRIMARY KEY,
            admissao_id INT NOT NULL,
            tipo VARCHAR(16) NOT NULL,
            situacao VARCHAR(10) NOT NULL DEFAULT 'entregue',
            arquivo_nome VARCHAR(200) NULL,
            dropbox_path VARCHAR(500) NULL,
            tamanho INT NULL,
            mime VARCHAR(80) NULL,
            enviado_por_cliente TINYINT(1) NOT NULL DEFAULT 1,
            usuario_id INT NULL,
            criado_em DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            KEY idx_admd_adm (admissao_id, tipo)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    _migrate("""
        CREATE TABLE IF NOT EXISTS dp_admissao_eventos (
            id INT AUTO_INCREMENT PRIMARY KEY,
            admissao_id INT NOT NULL,
            tipo VARCHAR(20) NOT NULL,
            texto VARCHAR(500) NULL,
            por VARCHAR(120) NULL,
            usuario_id INT NULL,
            criado_em DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            KEY idx_adme_adm (admissao_id, criado_em)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)

    print("✓ Migrations concluídas")


def dedup_nfe_vinculo():
    """
    Remove linhas duplicadas de nfe_produto_vinculo mantendo a mais recente (maior id).

    NÃO executar no boot automático — pode ser lento em tabelas grandes.
    Chamar manualmente via: python init_db.py --dedup
    """
    execute_query(
        """DELETE v_old
             FROM nfe_produto_vinculo v_old
             JOIN nfe_produto_vinculo v_new
               ON v_new.emit_cnpj          = v_old.emit_cnpj
              AND v_new.codigo_produto_xml  = v_old.codigo_produto_xml
              AND v_new.cliente_id         <=> v_old.cliente_id
              AND v_new.grupo_id           <=> v_old.grupo_id
              AND v_new.ramo_atividade_id  <=> v_old.ramo_atividade_id
              AND v_new.id > v_old.id""",
        fetch=False,
    )
    print("✓ Deduplicação de nfe_produto_vinculo concluída")


def create_admin_user():
    """Cria o usuário admin padrão se ainda não existir."""

    print("\nCriando usuário admin padrão...")

    # Verifica se já existe um admin usando o schema real (tipo_usuario)
    check_query = "SELECT id FROM usuarios WHERE tipo_usuario = 'ADMIN' LIMIT 1"
    existing_admin = execute_query(check_query, fetch=True, fetch_one=True)

    if existing_admin:
        print("✓ Já existe um usuário admin no sistema")
        return True

    # Cria admin padrão com o schema atual da tabela usuarios
    admin_email = "admin@qualicontax.com"
    admin_password = "admin123"
    admin_hash = hash_password(admin_password)

    insert_query = """
        INSERT INTO usuarios (nome, login, email, senha_hash, tipo_usuario, situacao)
        VALUES (%s, %s, %s, %s, %s, %s)
    """
    result = execute_query(insert_query, ("Administrador", "admin", admin_email, admin_hash, "ADMIN", "ATIVO"))

    if result:
        print("\n✓ Usuário admin criado com sucesso!")
        print(f"  Login: admin")
        print(f"  Email: {admin_email}")
        print(f"  Senha: {admin_password}")
        print("\n  ⚠️  IMPORTANTE: Altere a senha após o primeiro login!")
        return True
    else:
        print("✗ Erro ao criar usuário admin")
        return False


def main():
    """Função principal"""
    print("=" * 60)
    print("QUALICONTAX - Inicialização do Banco de Dados")
    print("=" * 60)
    print()

    run_migrations()

    if not create_admin_user():
        print("\n✗ Erro ao criar usuário admin.")
        sys.exit(1)

    if '--dedup' in sys.argv:
        dedup_nfe_vinculo()

    print("\n" + "=" * 60)
    print("✓ Inicialização concluída com sucesso!")
    print("=" * 60)
    print("\nVocê pode agora executar a aplicação com: gunicorn app:app --timeout 300")


if __name__ == '__main__':
    main()
