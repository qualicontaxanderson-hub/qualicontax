# -*- coding: utf-8 -*-
"""FICHA DE ADMISSÃO pelo link da empresa — DP › Admissões (16/12/2026).

Anderson (16/12/2026, com a Ficha_de_Admissao_Qualicontax.pdf em mãos): "Conseguimos por um link no nosso site
para os clientes preencherem e enviar os documentos?" — "Vamos fazer" — "Aprovado. Mas já vai arrumar o DP com
modelo novo".

O desenho
---------
* Cada empresa tem UM link fixo, ``/a/<token>``, sem senha (como a página da cobrança ``/c/<token>``). O token
  identifica a empresa; o cliente não digita CNPJ. O DP gera, copia e desliga o link em DP › Admissões › Links.
* A ficha é a do PDF: funcionário, data de admissão, cargo, salário, periculosidade, escala; e os sete documentos
  (exame admissional, RG, CPF, comprovante de endereço, CNH, PIS, certidão/CPF dos dependentes — os três últimos
  "se houver", que o cliente pode marcar "não tem").
* Documento no Dropbox, dado no banco (regra da casa): cada arquivo vai para
  ``EMPRESAS/{nº - razão}/DP/ADMISSOES/{funcionário}/`` e a linha de dp_admissao_docs guarda o caminho.
* Situação: ``aberta`` enquanto o DP trabalha; ``registrada`` quando o DP carimba; ``cancelada``. Dentro de
  "aberta" a FASE é calculada: ``nova`` (ninguém do DP abriu), ``faltando`` (falta documento obrigatório),
  ``pronta`` (tudo entregue). Nada muda sozinho: o cliente só acrescenta; o DP decide.
* Aviso ao DP (departamento Pessoal, dp@) por e-mail a cada ficha nova e a cada documento que chega depois.
"""
import logging
import os
import re
import secrets
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from utils.db_helper import execute_query

logger = logging.getLogger(__name__)

APP_URL = os.getenv('APP_URL', 'https://app.qualicontax.com.br').rstrip('/')
TAMANHO_MAX = 15 * 1024 * 1024            # por arquivo (o app aceita 16 MB por requisição)
EXTENSOES = {'jpg', 'jpeg', 'png', 'pdf', 'heic', 'heif', 'webp'}

# Os sete documentos da ficha, na ordem do PDF. ``obrig``: sem ele a admissão não é registrada.
DOCS = [
    {'tipo': 'aso',         'nome': 'Exame admissional',               'curto': 'ASO',         'obrig': True,
     'dica': 'ASO feito pela clínica, com data e assinatura'},
    {'tipo': 'rg',          'nome': 'RG (frente e verso)',             'curto': 'RG',          'obrig': True,
     'dica': 'Pode ser a CIN. Foto nítida dos dois lados'},
    {'tipo': 'cpf',         'nome': 'CPF',                             'curto': 'CPF',         'obrig': True,
     'dica': 'Cartão, comprovante da Receita ou a CNH que já traz o CPF'},
    {'tipo': 'endereco',    'nome': 'Comprovante de endereço com CEP', 'curto': 'Endereço',    'obrig': True,
     'dica': 'Conta de luz, água ou telefone dos últimos 3 meses'},
    {'tipo': 'cnh',         'nome': 'CNH',                             'curto': 'CNH',         'obrig': False,
     'dica': 'Só se o funcionário tiver'},
    {'tipo': 'pis',         'nome': 'PIS',                             'curto': 'PIS',         'obrig': False,
     'dica': 'Cartão cidadão, carteira de trabalho ou extrato do FGTS'},
    {'tipo': 'dependentes', 'nome': 'Certidão de nascimento e CPF dos dependentes', 'curto': 'Dependentes',
     'obrig': False, 'dica': 'Um arquivo por dependente'},
]
DOC_POR_TIPO = {d['tipo']: d for d in DOCS}
DIAS = ['Seg', 'Ter', 'Qua', 'Qui', 'Sex', 'Sáb', 'Dom']
FASES = {  # código -> (rótulo, classe de cor)
    'nova': ('Nova', 'nova'), 'faltando': ('Faltando documento', 'falta'), 'pronta': ('Pronta para registrar', 'pronta'),
    'registrada': ('Registrada', 'ok'), 'cancelada': ('Cancelada', 'off'),
}


def _q(sql, p=(), one=False):
    r = execute_query(sql, p, fetch=True, fetch_one=one)
    return r if one else (r or [])


def _x(sql, p=()):
    return execute_query(sql, p, fetch=False)


# ---------------------------------------------------------------------------
# Conversões dos campos digitados
# ---------------------------------------------------------------------------
def _data(v):
    v = (v or '').strip()
    if not v:
        return None
    for fmt in ('%d/%m/%Y', '%Y-%m-%d', '%d/%m/%y'):
        try:
            return datetime.strptime(v, fmt).date()
        except ValueError:
            continue
    raise ValueError('Data de admissão inválida: use dia/mês/ano.')


def _dinheiro(v):
    v = (v or '').strip().replace('R$', '').replace(' ', '')
    if not v:
        return None
    if ',' in v:
        v = v.replace('.', '').replace(',', '.')
    try:
        d = Decimal(v)
    except InvalidOperation:
        raise ValueError('Salário inválido: use números, como 2.350,00.')
    if d < 0 or d > Decimal('999999'):
        raise ValueError('Salário fora do esperado.')
    return d.quantize(Decimal('0.01'))


def _hora(v):
    v = (v or '').strip()
    if not v:
        return None
    m = re.match(r'^(\d{1,2}):?(\d{2})$', v)
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise ValueError('Horário inválido: use hh:mm.')
    return '%02d:%02d' % (int(m.group(1)), int(m.group(2)))


def _dias(v):
    """'1,2,3' (1 = segunda) a partir de lista/str; devolve str ou None."""
    if isinstance(v, (list, tuple)):
        nums = [str(int(x)) for x in v if str(x).strip().isdigit() and 1 <= int(x) <= 7]
    else:
        nums = [x for x in re.split(r'[,; ]+', str(v or '')) if x.isdigit() and 1 <= int(x) <= 7]
    nums = sorted(set(nums), key=int)
    return ','.join(nums) or None


def _texto(v, n):
    v = re.sub(r'\s+', ' ', str(v or '')).strip()
    return v[:n] or None


def _bool(v):
    if v in (None, ''):
        return None
    return 1 if str(v).strip().lower() in ('1', 'sim', 's', 'true', 'on') else 0


def campos_da_ficha(form, so_presentes=False):
    """Dicionário pronto para gravar a partir do formulário (público ou do DP). ValueError com o porquê.
    ``so_presentes``: devolve só os campos que vieram no formulário (o Alterar do DP não traz "quem enviou";
    sem isso o salvar apagaria o WhatsApp do cliente)."""
    nome = _texto(form.get('funcionario_nome'), 150)
    if not nome or len(nome) < 5:
        raise ValueError('Escreva o nome completo do funcionário.')
    c = {
        'funcionario_nome': nome,
        'data_admissao': _data(form.get('data_admissao')),
        'cargo': _texto(form.get('cargo'), 120),
        'salario': _dinheiro(form.get('salario')),
        'periculosidade': _bool(form.get('periculosidade')),
        'escala_entrada': _hora(form.get('escala_entrada')),
        'escala_saida': _hora(form.get('escala_saida')),
        'escala_dias': _dias(form.getlist('escala_dias') if hasattr(form, 'getlist') else form.get('escala_dias')),
        'enviado_nome': _texto(form.get('enviado_nome'), 120),
        'enviado_whats': _texto(form.get('enviado_whats'), 30),
        'enviado_email': _texto(form.get('enviado_email'), 150),
        'observacao': _texto(form.get('observacao'), 2000),
    }
    if so_presentes:
        c = {k: v for k, v in c.items() if k in form}
    return c


# ---------------------------------------------------------------------------
# Formatação para a tela
# ---------------------------------------------------------------------------
def brl(v):
    if v in (None, ''):
        return ''
    s = f'{Decimal(v):,.2f}'
    return s.replace(',', 'X').replace('.', ',').replace('X', '.')


def dias_rotulo(v):
    """'1,2,3,4,5' -> 'seg a sex'; '1,2,3,4,5,6' -> 'seg a sáb'; outros -> 'Seg, Qua, Sex'."""
    nums = [int(x) for x in (v or '').split(',') if x.isdigit()]
    if not nums:
        return ''
    if nums == list(range(nums[0], nums[-1] + 1)) and len(nums) >= 3:
        return f'{DIAS[nums[0] - 1].lower()} a {DIAS[nums[-1] - 1].lower()}'
    return ', '.join(DIAS[n - 1] for n in nums)


def escala_rotulo(a):
    partes = []
    if a.get('escala_entrada') and a.get('escala_saida'):
        partes.append(f"{a['escala_entrada']} às {a['escala_saida']}")
    d = dias_rotulo(a.get('escala_dias'))
    if d:
        partes.append(d)
    return ' · '.join(partes)


# ---------------------------------------------------------------------------
# Link da empresa
# ---------------------------------------------------------------------------
_SQL_LINK = """SELECT l.*, c.numero_cliente, c.nome_razao_social, c.cpf_cnpj, c.tipo_pessoa, c.situacao AS cliente_situacao
                 FROM dp_admissao_links l JOIN clientes c ON c.id = l.cliente_id"""


def link_por_token(token):
    if not token or len(token) < 20 or len(token) > 48:
        return None
    return _q(_SQL_LINK + ' WHERE l.token = %s AND l.ativo = 1', (token,), one=True)


def link_por_cliente(cliente_id):
    return _q(_SQL_LINK + ' WHERE l.cliente_id = %s AND l.ativo = 1 ORDER BY l.id DESC LIMIT 1', (cliente_id,), one=True)


def link_gerar(cliente_id, usuario_id=None):
    """Devolve o link ativo da empresa; cria se não houver. Idempotente."""
    ja = link_por_cliente(cliente_id)
    if ja:
        return ja
    tok = secrets.token_urlsafe(24)                         # 32 caracteres, 192 bits — como o /c/<token>
    _x('INSERT INTO dp_admissao_links (cliente_id, token, criado_por) VALUES (%s, %s, %s)', (cliente_id, tok, usuario_id))
    return link_por_cliente(cliente_id)


def link_desativar(cliente_id):
    _x('UPDATE dp_admissao_links SET ativo = 0 WHERE cliente_id = %s AND ativo = 1', (cliente_id,))


def link_url(token):
    return f'{APP_URL}/a/{token}'


def link_registrar_acesso(link_id):
    _x('UPDATE dp_admissao_links SET acessos = acessos + 1, ultimo_acesso_em = NOW() WHERE id = %s', (link_id,))


def links_das_empresas(busca=''):
    """Empresas ativas (PJ) com o estado do link, para DP › Admissões › Links."""
    where, p = ["c.avulso = 0", "c.situacao = 'ATIVO'", "c.tipo_pessoa = 'PJ'"], []
    if busca:
        dig = re.sub(r'\D', '', busca)
        where.append('(c.nome_razao_social LIKE %s OR c.numero_cliente = %s OR REPLACE(REPLACE(REPLACE(c.cpf_cnpj, ".", ""), "/", ""), "-", "") LIKE %s)')
        p += [f'%{busca}%', dig or '-1', f'%{dig or "zzz"}%']
    return _q(f"""SELECT c.id, c.numero_cliente, c.nome_razao_social, c.cpf_cnpj,
                         l.token, l.acessos, l.ultimo_acesso_em, l.criado_em AS link_em,
                         (SELECT COUNT(*) FROM dp_admissoes a WHERE a.cliente_id = c.id) AS fichas,
                         (SELECT COUNT(*) FROM dp_admissoes a WHERE a.cliente_id = c.id AND a.situacao = 'aberta') AS abertas
                    FROM clientes c
               LEFT JOIN dp_admissao_links l ON l.cliente_id = c.id AND l.ativo = 1
                   WHERE {' AND '.join(where)}
                ORDER BY c.numero_cliente, c.nome_razao_social""", p)


# ---------------------------------------------------------------------------
# A ficha
# ---------------------------------------------------------------------------
_SQL_ADM = """SELECT a.*, c.numero_cliente, c.nome_razao_social, c.cpf_cnpj, c.tipo_pessoa,
                     u.nome AS responsavel_nome, ur.nome AS registrada_por_nome
                FROM dp_admissoes a
                JOIN clientes c ON c.id = a.cliente_id
           LEFT JOIN usuarios u ON u.id = a.responsavel_id
           LEFT JOIN usuarios ur ON ur.id = a.registrada_por"""


def get(adm_id):
    a = _q(_SQL_ADM + ' WHERE a.id = %s', (adm_id,), one=True)
    if a:
        _enfeitar(a, docs_de(adm_id))
    return a


def docs_de(adm_id):
    return _q("""SELECT d.*, u.nome AS usuario_nome FROM dp_admissao_docs d LEFT JOIN usuarios u ON u.id = d.usuario_id
                  WHERE d.admissao_id = %s ORDER BY d.id""", (adm_id,))


def _enfeitar(a, docs):
    """Acrescenta à ficha: lista de documentos por tipo (com estado), fase, rótulos."""
    por_tipo = {d['tipo']: [] for d in DOCS}
    for d in docs:
        por_tipo.setdefault(d['tipo'], []).append(d)
    lista, faltam = [], []
    for d in DOCS:
        arqs = [x for x in por_tipo.get(d['tipo'], []) if x['situacao'] == 'entregue']
        nao_tem = any(x['situacao'] == 'nao_tem' for x in por_tipo.get(d['tipo'], []))
        if arqs:
            st = 'ok'
        elif nao_tem:
            st = 'nao'
        else:
            st = 'falta'
            if d['obrig']:
                faltam.append(d)
        lista.append(dict(d, st=st, arquivos=arqs, nao_tem_id=next((x['id'] for x in por_tipo.get(d['tipo'], []) if x['situacao'] == 'nao_tem'), None)))
    a['docs'] = lista
    a['faltam'] = faltam
    a['n_entregues'] = sum(1 for d in lista if d['st'] == 'ok')
    if a['situacao'] in ('registrada', 'cancelada'):
        a['fase'] = a['situacao']
    elif not a.get('visto_em'):
        a['fase'] = 'nova'
    elif faltam:
        a['fase'] = 'faltando'
    else:
        a['fase'] = 'pronta'
    a['fase_rotulo'], a['fase_cor'] = FASES[a['fase']]
    a['salario_fmt'] = brl(a.get('salario'))
    a['escala_fmt'] = escala_rotulo(a)
    a['data_fmt'] = a['data_admissao'].strftime('%d/%m/%Y') if a.get('data_admissao') else ''
    return a


def listar(cliente_id=None, link_id=None, dias_fechadas=60):
    """Fichas abertas + as fechadas (registradas/canceladas) dos últimos ``dias_fechadas`` dias, enfeitadas."""
    where, p = [], []
    if cliente_id:
        where.append('a.cliente_id = %s'); p.append(cliente_id)
    if link_id:
        where.append('a.link_id = %s'); p.append(link_id)
    where.append("(a.situacao = 'aberta' OR COALESCE(a.registrada_em, a.cancelada_em, a.criado_em) >= CURDATE() - INTERVAL %s DAY)")
    p.append(int(dias_fechadas))
    rows = _q(_SQL_ADM + ' WHERE ' + ' AND '.join(where) + ' ORDER BY a.situacao = \'aberta\' DESC, a.criado_em DESC', p)
    if not rows:
        return []
    ids = [r['id'] for r in rows]
    docs = _q(f"SELECT * FROM dp_admissao_docs WHERE admissao_id IN ({','.join(['%s'] * len(ids))}) ORDER BY id", ids)
    por = {}
    for d in docs:
        por.setdefault(d['admissao_id'], []).append(d)
    for r in rows:
        _enfeitar(r, por.get(r['id'], []))
    return rows


def kpis(fichas):
    k = {'nova': 0, 'faltando': 0, 'pronta': 0, 'registrada_mes': 0, 'abertas': 0}
    mes = date.today().replace(day=1)
    for a in fichas:
        if a['situacao'] == 'aberta':
            k['abertas'] += 1
            k[a['fase']] += 1
        elif a['situacao'] == 'registrada' and a.get('registrada_em') and a['registrada_em'].date() >= mes:
            k['registrada_mes'] += 1
    return k


def criar(cliente_id, campos, link_id=None, origem='link', usuario_id=None, por=None):
    cols = ['cliente_id', 'link_id', 'origem', 'criado_por'] + list(campos)
    vals = [cliente_id, link_id, origem, usuario_id] + list(campos.values())
    aid = _x(f"INSERT INTO dp_admissoes ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))})", vals)
    evento(aid, 'criada', 'Ficha enviada pelo link da empresa' if origem == 'link' else 'Ficha aberta pelo DP',
           por or campos.get('enviado_nome'), usuario_id)
    return aid


CAMPOS_EDITAVEIS = ('funcionario_nome', 'data_admissao', 'cargo', 'salario', 'periculosidade', 'escala_entrada',
                    'escala_saida', 'escala_dias', 'enviado_nome', 'enviado_whats', 'enviado_email', 'observacao')
ROTULOS = {'funcionario_nome': 'nome', 'data_admissao': 'data de admissão', 'cargo': 'cargo', 'salario': 'salário',
           'periculosidade': 'periculosidade', 'escala_entrada': 'entrada', 'escala_saida': 'saída', 'escala_dias': 'dias',
           'enviado_nome': 'quem enviou', 'enviado_whats': 'WhatsApp', 'enviado_email': 'e-mail', 'observacao': 'observação'}


def atualizar(adm_id, campos, usuario_id=None, por=None):
    """Grava só o que mudou; devolve a lista de rótulos alterados."""
    atual = _q('SELECT * FROM dp_admissoes WHERE id = %s', (adm_id,), one=True)
    if not atual:
        raise ValueError('Ficha não encontrada.')
    mudou = {k: v for k, v in campos.items() if k in CAMPOS_EDITAVEIS and _norm(v) != _norm(atual.get(k))}
    if not mudou:
        return []
    sets = ', '.join(f'{k} = %s' for k in mudou)
    _x(f'UPDATE dp_admissoes SET {sets} WHERE id = %s', list(mudou.values()) + [adm_id])
    evento(adm_id, 'editada', 'Alterou: ' + ', '.join(ROTULOS.get(k, k) for k in mudou), por, usuario_id)
    return [ROTULOS.get(k, k) for k in mudou]


def _norm(v):
    if isinstance(v, Decimal):
        return str(v.quantize(Decimal('0.01')))
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    if v in (None, ''):
        return None
    return str(v)


def marcar_visto(adm_id, usuario_id):
    """Primeira vez que alguém do DP abre a ficha: deixa de ser 'nova'."""
    _x('UPDATE dp_admissoes SET visto_em = NOW() WHERE id = %s AND visto_em IS NULL', (adm_id,))


def assumir(adm_id, usuario_id, nome):
    _x('UPDATE dp_admissoes SET responsavel_id = %s, visto_em = COALESCE(visto_em, NOW()) WHERE id = %s', (usuario_id, adm_id))
    evento(adm_id, 'assumida', f'{nome} está cuidando', nome, usuario_id)


def registrar_admissao(adm_id, usuario_id, nome, forcar=False):
    a = get(adm_id)
    if not a or a['situacao'] != 'aberta':
        raise ValueError('Esta ficha não está aberta.')
    if a['faltam'] and not forcar:
        raise ValueError('Ainda falta: ' + ', '.join(d['nome'] for d in a['faltam']) + '.')
    _x("UPDATE dp_admissoes SET situacao = 'registrada', registrada_em = NOW(), registrada_por = %s, "
       "responsavel_id = COALESCE(responsavel_id, %s) WHERE id = %s", (usuario_id, usuario_id, adm_id))
    evento(adm_id, 'registrada', 'Admissão registrada' + (' (com documento faltando, por decisão do DP)' if a['faltam'] else ''), nome, usuario_id)


def reabrir(adm_id, usuario_id, nome):
    _x("UPDATE dp_admissoes SET situacao = 'aberta', registrada_em = NULL, registrada_por = NULL, cancelada_em = NULL, "
       "cancelada_por = NULL, cancelada_motivo = NULL WHERE id = %s", (adm_id,))
    evento(adm_id, 'reaberta', 'Ficha reaberta', nome, usuario_id)


def cancelar(adm_id, usuario_id, nome, motivo):
    motivo = _texto(motivo, 255)
    if not motivo:
        raise ValueError('Diga o motivo do cancelamento.')
    _x("UPDATE dp_admissoes SET situacao = 'cancelada', cancelada_em = NOW(), cancelada_por = %s, cancelada_motivo = %s WHERE id = %s",
       (usuario_id, motivo, adm_id))
    evento(adm_id, 'cancelada', 'Cancelada: ' + motivo, nome, usuario_id)


def marcar_cobrada(adm_id, usuario_id, nome):
    _x('UPDATE dp_admissoes SET cobrado_em = NOW(), cobrado_por = %s WHERE id = %s', (usuario_id, adm_id))
    evento(adm_id, 'cobrada', 'Cobrou os documentos que faltam pelo WhatsApp', nome, usuario_id)


def evento(adm_id, tipo, texto, por=None, usuario_id=None):
    try:
        _x('INSERT INTO dp_admissao_eventos (admissao_id, tipo, texto, por, usuario_id) VALUES (%s, %s, %s, %s, %s)',
           (adm_id, tipo, (texto or '')[:500], (por or '')[:120] or None, usuario_id))
    except Exception:
        logger.exception('[admissao] evento não gravado (%s, %s)', adm_id, tipo)


def eventos(adm_id):
    return _q('SELECT * FROM dp_admissao_eventos WHERE admissao_id = %s ORDER BY id', (adm_id,))


# ---------------------------------------------------------------------------
# Documentos (arquivo no Dropbox, linha no banco)
# ---------------------------------------------------------------------------
def _pasta(a):
    from utils import dropbox_sync
    svc = dropbox_sync.DropboxService()
    pasta_emp = dropbox_sync._build_empresa_folder(a.get('numero_cliente'), a.get('nome_razao_social') or '')
    func = dropbox_sync._sanitize_folder_name(a['funcionario_nome'].upper())[:60].strip()
    return svc, svc._build_path('EMPRESAS', pasta_emp, 'DP', 'ADMISSOES', f"{func} ({a['id']})")


def extensao(nome, mime=''):
    ext = (nome or '').rsplit('.', 1)[-1].lower() if '.' in (nome or '') else ''
    if ext == 'jpeg':
        ext = 'jpg'
    if ext not in EXTENSOES:
        ext = {'image/jpeg': 'jpg', 'image/png': 'png', 'application/pdf': 'pdf', 'image/heic': 'heic', 'image/webp': 'webp'}.get(mime or '', '')
    return ext


def doc_adicionar(a, tipo, nome_arquivo, conteudo, mime=None, por_cliente=True, usuario_id=None, por=None):
    """Sobe o arquivo para a pasta da empresa e grava a linha. ValueError com texto para a tela."""
    d = DOC_POR_TIPO.get(tipo)
    if not d:
        raise ValueError('Documento desconhecido.')
    if a['situacao'] != 'aberta':
        raise ValueError('Esta ficha já foi fechada; fale com o escritório.')
    if not conteudo:
        raise ValueError('O arquivo veio vazio.')
    if len(conteudo) > TAMANHO_MAX:
        raise ValueError('Arquivo acima de 15 MB. Tire a foto de novo ou mande em PDF.')
    ext = extensao(nome_arquivo, mime)
    if not ext:
        raise ValueError('Mande foto (JPG, PNG, HEIC) ou PDF.')
    n = 1 + len([x for x in docs_de(a['id']) if x['tipo'] == tipo and x['situacao'] == 'entregue'])
    svc, pasta = _pasta(a)
    nome_final = f"{d['curto'].upper().replace(' ', '_')}{'' if n == 1 else '-' + str(n)}.{ext}"
    path = f'{pasta}/{nome_final}'
    try:
        ok = svc.upload_bytes(path, conteudo)
    except Exception as exc:
        logger.warning('[admissao] upload falhou %s: %s', path, exc)
        ok = False
    if not ok:
        raise ValueError('Não consegui guardar o arquivo agora. Tente de novo em instantes.')
    # se antes estava marcado "não tem", a marca sai: chegou o arquivo
    _x("DELETE FROM dp_admissao_docs WHERE admissao_id = %s AND tipo = %s AND situacao = 'nao_tem'", (a['id'], tipo))
    did = _x("""INSERT INTO dp_admissao_docs (admissao_id, tipo, situacao, arquivo_nome, dropbox_path, tamanho, mime, enviado_por_cliente, usuario_id)
                VALUES (%s, %s, 'entregue', %s, %s, %s, %s, %s, %s)""",
             (a['id'], tipo, (nome_arquivo or nome_final)[:200], path[:500], len(conteudo), (mime or '')[:80] or None,
              1 if por_cliente else 0, usuario_id))
    if not a.get('pasta_dropbox'):
        _x('UPDATE dp_admissoes SET pasta_dropbox = %s WHERE id = %s', (pasta[:400], a['id']))
    evento(a['id'], 'documento', f"Chegou: {d['nome']} ({nome_final}, {len(conteudo) // 1024} KB)", por, usuario_id)
    return {'id': did, 'tipo': tipo, 'nome': nome_final, 'tamanho': len(conteudo), 'path': path}


def doc_nao_tem(a, tipo, por=None, usuario_id=None):
    d = DOC_POR_TIPO.get(tipo)
    if not d or d['obrig']:
        raise ValueError('Este documento é obrigatório.')
    if any(x['tipo'] == tipo and x['situacao'] == 'entregue' for x in docs_de(a['id'])):
        raise ValueError('Já há arquivo deste documento.')
    if any(x['tipo'] == tipo and x['situacao'] == 'nao_tem' for x in docs_de(a['id'])):
        return
    _x("INSERT INTO dp_admissao_docs (admissao_id, tipo, situacao, enviado_por_cliente, usuario_id) VALUES (%s, %s, 'nao_tem', %s, %s)",
       (a['id'], tipo, 0 if usuario_id else 1, usuario_id))
    evento(a['id'], 'nao_tem', f"{d['nome']}: não tem", por, usuario_id)


def doc_desmarcar_nao_tem(a, tipo, por=None, usuario_id=None):
    _x("DELETE FROM dp_admissao_docs WHERE admissao_id = %s AND tipo = %s AND situacao = 'nao_tem'", (a['id'], tipo))


def doc_remover(doc_id, por=None, usuario_id=None):
    """Só o DP (Excluir). A linha sai; o arquivo fica no Dropbox (o DP apaga lá se quiser)."""
    d = _q('SELECT * FROM dp_admissao_docs WHERE id = %s', (doc_id,), one=True)
    if not d:
        return None
    _x('DELETE FROM dp_admissao_docs WHERE id = %s', (doc_id,))
    evento(d['admissao_id'], 'doc_removido', f"Tirou da ficha: {DOC_POR_TIPO.get(d['tipo'], {}).get('nome', d['tipo'])} ({d.get('arquivo_nome') or ''})", por, usuario_id)
    return d


def doc_bytes(doc):
    """Conteúdo do arquivo (bytes) para o DP ver no navegador; None se o Dropbox não devolver."""
    if not doc or not doc.get('dropbox_path'):
        return None
    from utils import dropbox_sync
    try:
        return dropbox_sync.DropboxService().download_file(doc['dropbox_path'])
    except Exception as exc:
        logger.warning('[admissao] download falhou %s: %s', doc['dropbox_path'], exc)
        return None


# ---------------------------------------------------------------------------
# WhatsApp e e-mail
# ---------------------------------------------------------------------------
def texto_whatsapp_cobranca(a, token):
    faltam = ', '.join(d['nome'] for d in a['faltam']) or 'nenhum'
    return (f"Olá! Aqui é do Departamento Pessoal da Qualicontax. Para registrar a admissão de "
            f"*{a['funcionario_nome']}* ({a['nome_razao_social']}) ainda falta: {faltam}.\n"
            f"É só anexar por este link, pelo próprio celular: {link_url(token)}/f/{a['id']}\n"
            f"Qualquer dúvida, responda por aqui.")


def texto_whatsapp_link(cliente_nome, token):
    return (f"Olá! Aqui é do Departamento Pessoal da Qualicontax. Quando a {cliente_nome} for admitir um funcionário, "
            f"preencha a ficha e anexe os documentos por este link, pelo próprio celular: {link_url(token)}\n"
            f"O link é só da sua empresa; guarde-o para as próximas admissões.")


def wa_link(fone, texto):
    from urllib.parse import quote
    d = ''.join(ch for ch in str(fone or '') if ch.isdigit())
    if len(d) in (10, 11):
        d = '55' + d
    if len(d) not in (12, 13):
        return 'https://wa.me/?text=' + quote(texto, safe='')
    return 'https://wa.me/%s?text=%s' % (d, quote(texto, safe=''))


def email_do_dp():
    r = _q("SELECT email FROM departamentos WHERE nome = 'Pessoal' AND ativo = 1 LIMIT 1", one=True)
    return (r or {}).get('email') or 'dp@qualicontax.com.br'


def avisar_dp(adm_id, assunto_curto, o_que, minutos_entre=30):
    """E-mail interno ao DP: ficha nova ou documento que chegou depois. No máximo um a cada ``minutos_entre``
    por ficha (o cliente anexa um arquivo de cada vez). Nunca estoura."""
    try:
        from html import escape
        from utils.email_envio import enviar
        a = get(adm_id)
        if not a:
            return
        if assunto_curto != 'Ficha nova' and _q("""SELECT 1 FROM dp_admissao_eventos WHERE admissao_id = %s AND tipo = 'aviso_dp'
                                                  AND criado_em >= NOW() - INTERVAL %s MINUTE LIMIT 1""", (adm_id, int(minutos_entre)), one=True):
            return
        evento(adm_id, 'aviso_dp', f'Aviso por e-mail ao DP: {assunto_curto}', 'sistema')
        url = f"{APP_URL}/dp/admissoes/{a['id']}"
        faltam = ', '.join(d['nome'] for d in a['faltam']) or 'nada — documentos completos'
        linhas = [('Empresa', f"{a.get('numero_cliente') or ''} · {a['nome_razao_social']}"), ('Funcionário', a['funcionario_nome']),
                  ('Admissão em', a['data_fmt'] or '—'), ('Cargo · salário', f"{a.get('cargo') or '—'} · R$ {a['salario_fmt'] or '—'}"),
                  ('Escala', a['escala_fmt'] or '—'), ('Periculosidade', {1: 'Sim', 0: 'Não'}.get(a.get('periculosidade'), '—')),
                  ('Enviado por', f"{a.get('enviado_nome') or '—'} · {a.get('enviado_whats') or ''} {a.get('enviado_email') or ''}"),
                  ('Falta', faltam)]
        tab = ''.join(f'<tr><td style="padding:4px 10px 4px 0;color:#667085;white-space:nowrap">{escape(k)}</td><td style="padding:4px 0"><b>{escape(str(v))}</b></td></tr>' for k, v in linhas)
        html = (f'<div style="font:15px/1.5 -apple-system,Segoe UI,Roboto,Arial,sans-serif;color:#1f2933">'
                f'<p style="font-size:12px;letter-spacing:.6px;text-transform:uppercase;color:#2f8f3e;font-weight:800;margin:0 0 6px">DP · Admissões</p>'
                f'<h2 style="margin:0 0 10px;font-size:19px">{escape(o_que)}</h2><table style="border-collapse:collapse">{tab}</table>'
                f'<p style="margin:16px 0"><a href="{url}" style="background:#1e4d2b;color:#fff;text-decoration:none;padding:10px 16px;border-radius:10px;font-weight:700">Abrir a ficha no sistema</a></p>'
                f'<p style="color:#667085;font-size:13px">Aviso automático do Qualicontax. Os arquivos estão na pasta da empresa no Dropbox (DP › ADMISSOES).</p></div>')
        texto = o_que + '\n' + '\n'.join(f'{k}: {v}' for k, v in linhas) + f'\n{url}'
        enviar([email_do_dp()], f"[Admissão] {assunto_curto} — {a['funcionario_nome']} · {a['nome_razao_social']}",
               html, texto, servico='Admissao', cliente=False, referencia=('admissao', a['id']))
    except Exception:
        logger.exception('[admissao] aviso ao DP falhou (%s)', adm_id)
