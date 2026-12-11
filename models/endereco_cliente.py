"""Modelo de Endereço de Cliente"""
from utils.db_helper import execute_query


def _mai(v):
    """Endereço SEMPRE em maiúsculas e sem espaço repetido (19/10/2026): a busca
    por CEP devolve "Rua Jaime Taveira"/"São Paulo" e a digitação vem de todo
    jeito — com duas grafias nenhum filtro nem relatório agrupa."""
    t = ' '.join(str(v).split()).upper() if v is not None else ''
    return t or None


# "Sem número" escrito de um jeito só (10/11/2026). Nos 578 endereços havia S/N, SN, S N, SNR, S/NR —
# Anderson: "ter um botão para clicar Sem Número até para termos controle futuro e organização".
SEM_NUMERO = 'S/N'
_SN_VARIANTES = {'SN', 'S/N', 'S N', 'S.N', 'S.N.', 'S/N.', 'SNR', 'S/NR', 'S/NO', 'S/Nº', 'SN°', 'SNº', 'S/N°',
                 'SEM NUMERO', 'SEM NÚMERO', 'SEM NUM', 'SEM N', 'S-N'}


def _numero(v):
    t = _mai(v)
    if t and (t in _SN_VARIANTES or t.replace(' ', '') in _SN_VARIANTES):
        return SEM_NUMERO
    return t


def complemento_tipos():
    """Os tipos de complemento (QUADRA, LOTE, SALA...) na ordem dos botões da tela."""
    return execute_query("""SELECT id, nome FROM enderecos_complemento_tipos WHERE ativo = 1
                             ORDER BY ordem, nome""", fetch=True) or []


def complemento_tipo_criar(nome, usuario_id):
    """Inclui um tipo novo (fica registrado quem criou). Devolve (id, nome, ja_existia)."""
    nome = (_mai(nome) or '')[:30]
    if not nome:
        return None, None, False
    ja = execute_query('SELECT id, nome, ativo FROM enderecos_complemento_tipos WHERE nome = %s',
                       (nome,), fetch=True, fetch_one=True)
    if ja:
        if not ja['ativo']:
            execute_query('UPDATE enderecos_complemento_tipos SET ativo = 1 WHERE id = %s', (ja['id'],), fetch=False)
        return ja['id'], ja['nome'], True
    novo = execute_query('INSERT INTO enderecos_complemento_tipos (nome, ordem, criado_por) VALUES (%s, 500, %s)',
                         (nome, usuario_id))
    return novo, nome, False


class EnderecoCliente:
    """Classe para gestão de endereços de clientes"""
    
    @staticmethod
    def get_by_cliente(cliente_id):
        """
        Busca todos os endereços de um cliente.
        
        Args:
            cliente_id (int): ID do cliente
            
        Returns:
            list: Lista de endereços
        """
        query = """
            SELECT id, cliente_id, tipo, cep, logradouro, numero, complemento,
                   bairro, cidade, estado, pais, principal
            FROM enderecos_clientes
            WHERE cliente_id = %s
            ORDER BY principal DESC, id DESC
        """
        return execute_query(query, (cliente_id,), fetch=True) or []
    
    @staticmethod
    def get_by_id(endereco_id):
        """
        Busca endereço por ID.
        
        Args:
            endereco_id (int): ID do endereço
            
        Returns:
            dict: Dados do endereço ou None
        """
        query = """
            SELECT id, cliente_id, tipo, cep, logradouro, numero, complemento,
                   bairro, cidade, estado, pais, principal
            FROM enderecos_clientes
            WHERE id = %s
        """
        return execute_query(query, (endereco_id,), fetch=True, fetch_one=True)
    
    @staticmethod
    def conferir_cep(cep, cidade, estado):
        """09/12/2026 — Anderson: "não permitir que cadastrem CEP que não condiza com o município e o estado".
        Todo endereço que entra ou muda passa aqui: CEP com 8 números, existente nos Correios e do mesmo
        município/UF do endereço (utils.cep.conferir levanta ValueError com a frase para a tela). Devolve
        (cep no formato 00000-000, cidade, estado) — cidade/UF em branco vêm do próprio CEP."""
        from utils import cep as CEP
        dados = CEP.conferir(cep, cidade, estado)
        if dados:
            cidade = (cidade or '').strip() or dados.get('localidade') or cidade
            estado = (estado or '').strip() or dados.get('uf') or estado
        return CEP.formatar(cep), cidade, estado

    @staticmethod
    def create(cliente_id, tipo, cep, logradouro, numero, complemento=None,
               bairro=None, cidade=None, estado=None, pais='Brasil', principal=False):
        """
        Cria novo endereço.
        
        Args:
            cliente_id (int): ID do cliente
            tipo (str): Tipo de endereço (COMERCIAL, RESIDENCIAL, CORRESPONDENCIA)
            cep (str): CEP
            logradouro (str): Logradouro
            numero (str): Número
            complemento (str, optional): Complemento
            bairro (str, optional): Bairro
            cidade (str, optional): Cidade
            estado (str, optional): Estado
            pais (str, optional): País. Defaults to 'Brasil'
            principal (bool, optional): Se é endereço principal. Defaults to False
            
        Returns:
            int: ID do endereço criado ou None
        """
        cep, cidade, estado = EnderecoCliente.conferir_cep(cep, cidade, estado)
        # Se for marcado como principal, desmarca os outros
        if principal:
            EnderecoCliente.set_principal(cliente_id, None)

        query = """
            INSERT INTO enderecos_clientes (
                cliente_id, tipo, cep, logradouro, numero, complemento,
                bairro, cidade, estado, pais, principal
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """
        params = (
            cliente_id, tipo, cep, _mai(logradouro), _numero(numero), _mai(complemento),
            _mai(bairro), _mai(cidade), _mai(estado), pais, principal
        )
        return execute_query(query, params)
    
    @staticmethod
    def update(endereco_id, tipo, cep, logradouro, numero, complemento=None,
               bairro=None, cidade=None, estado=None, pais='Brasil', principal=False):
        """
        Atualiza dados do endereço.
        
        Args:
            endereco_id (int): ID do endereço
            tipo (str): Tipo de endereço
            cep (str): CEP
            logradouro (str): Logradouro
            numero (str): Número
            complemento (str, optional): Complemento
            bairro (str, optional): Bairro
            cidade (str, optional): Cidade
            estado (str, optional): Estado
            pais (str, optional): País
            principal (bool, optional): Se é endereço principal
            
        Returns:
            int: ID do endereço ou None
        """
        cep, cidade, estado = EnderecoCliente.conferir_cep(cep, cidade, estado)
        # Se for marcado como principal, desmarca os outros
        if principal:
            endereco = EnderecoCliente.get_by_id(endereco_id)
            if endereco:
                EnderecoCliente.set_principal(endereco['cliente_id'], endereco_id)

        query = """
            UPDATE enderecos_clientes
            SET tipo = %s, cep = %s, logradouro = %s, numero = %s,
                complemento = %s, bairro = %s, cidade = %s, estado = %s,
                pais = %s, principal = %s
            WHERE id = %s
        """
        params = (
            tipo, cep, _mai(logradouro), _numero(numero), _mai(complemento),
            _mai(bairro), _mai(cidade), _mai(estado), pais, principal, endereco_id
        )
        return execute_query(query, params)
    
    @staticmethod
    def delete(endereco_id):
        """
        Remove endereço.
        
        Args:
            endereco_id (int): ID do endereço
            
        Returns:
            int: ID do endereço ou None
        """
        query = "DELETE FROM enderecos_clientes WHERE id = %s"
        return execute_query(query, (endereco_id,))
    
    @staticmethod
    def set_principal(cliente_id, endereco_id):
        """
        Define um endereço como principal e desmarca os outros.
        
        Args:
            cliente_id (int): ID do cliente
            endereco_id (int): ID do endereço a ser marcado como principal (None para desmarcar todos)
            
        Returns:
            bool: True se bem-sucedido
        """
        # Primeiro, desmarca todos os endereços do cliente
        query = """
            UPDATE enderecos_clientes
            SET principal = FALSE
            WHERE cliente_id = %s
        """
        execute_query(query, (cliente_id,))
        
        # Depois, marca o endereço especificado como principal
        if endereco_id:
            query = """
                UPDATE enderecos_clientes
                SET principal = TRUE
                WHERE id = %s AND cliente_id = %s
            """
            return execute_query(query, (endereco_id, cliente_id)) is not None
        
        return True
