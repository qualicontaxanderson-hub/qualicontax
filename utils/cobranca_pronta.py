# -*- coding: utf-8 -*-
"""O que o cadastro precisa ter para a cobrança sair (09/12/2026).

Caso real: a Efí recusou o boleto do lançamento 120 (FLAVIO RODRIGUES DA MATA) porque o CEP do
cadastro tinha 7 dígitos — e a equipe só soube na aprovação, com a frase técnica do banco. Anderson:
"ao lançarem Orçamento, Proposta ou Lançamentos, sempre que tiver algo que não está preenchido, o
sistema tem que acusar: faltou e-mail, nem cadastra, tem que ir e cadastrar; faltou telefone, tem
que cadastrar; faltou endereço, tem que cadastrar".

O que cada banco recebe de quem paga (pelas integrações do próprio app):
- Bradesco: nome, CPF/CNPJ e o ENDEREÇO INTEIRO (CEP de 8 números, rua, número, bairro, cidade, UF)
  são campos obrigatórios do registro; e-mail vai junto; telefone não vai.
- Efí: nome e CPF/CNPJ; telefone com DDD; endereço só vai se estiver inteiro (CEP de 8 números, rua,
  cidade e UF — e a Efí recusa o boleto todo se o CEP vier com outro tamanho); e-mail quando a Efí avisa.
- Cora e Sicredi: nome e CPF/CNPJ; e-mail, telefone e endereço vão quando existem e estão inteiros.
E o app manda o boleto por e-mail (só e-mail de contato) e cobra pelo WhatsApp (telefone).

A regra única, então: e-mail de contato, telefone e endereço inteiro. Quem confere é ``pendencias()``;
as caixas de Orçamento, Proposta e Lançamentos chamam antes de gravar, e a cobrança confere de novo
antes de chamar o banco (``_cobrar_avulso``), para nunca mais a recusa chegar pela frase do banco.
"""
import re

from utils.db_helper import execute_query

CHAVES = ('email', 'telefone', 'endereco')
TITULOS = {'email': 'E-mail de contato', 'telefone': 'Telefone', 'endereco': 'Endereço inteiro'}
# âncora da ficha do cadastro onde cada pendência se resolve
ANCORAS = {'email': '#contatos', 'telefone': '#contatos', 'endereco': '#enderecos'}


def _dig(v):
    return re.sub(r'\D', '', str(v or ''))


def nome_do_cliente(cliente_id):
    r = execute_query('SELECT nome_razao_social AS n FROM clientes WHERE id = %s', (cliente_id,), fetch=True, fetch_one=True) or {}
    return r.get('n') or 'A empresa'


def telefone_valido(v):
    """Telefone brasileiro com DDD: 10 (fixo) ou 11 (celular) números; aceita o 55 na frente."""
    d = _dig(v)
    if len(d) in (12, 13) and d.startswith('55'):
        d = d[2:]
    return d if len(d) in (10, 11) else ''


def fmt_telefone(d):
    d = telefone_valido(d)
    if not d:
        return ''
    return '(%s) %s-%s' % (d[:2], d[2:-4], d[-4:])


def telefones_do_cliente(cliente_id):
    """Telefones que valem (10 ou 11 números) dos contatos ativos e, na pessoa física, da própria
    pessoa. [{numero, fmt, nome, fonte}] sem repetir número."""
    c = execute_query('SELECT nome_razao_social, tipo_pessoa, telefone, celular FROM clientes WHERE id = %s',
                      (cliente_id,), fetch=True, fetch_one=True) or {}
    rows = execute_query("""SELECT nome, telefone, celular FROM contatos_clientes
                             WHERE cliente_id = %s AND COALESCE(ativo, 1) = 1 ORDER BY principal DESC, id""",
                         (cliente_id,), fetch=True) or []
    out, vistos = [], set()

    def add(v, nome, fonte):
        d = telefone_valido(v)
        if d and d not in vistos:
            vistos.add(d)
            out.append({'numero': d, 'fmt': fmt_telefone(d), 'nome': (nome or '').strip(), 'fonte': fonte})

    for r in rows:
        add(r.get('celular'), r.get('nome'), 'contato')
        add(r.get('telefone'), r.get('nome'), 'contato')
    if (c.get('tipo_pessoa') or '') == 'PF':
        add(c.get('celular'), c.get('nome_razao_social'), 'a própria pessoa')
        add(c.get('telefone'), c.get('nome_razao_social'), 'a própria pessoa')
    return out


def endereco_do_cliente(cliente_id):
    """O endereço que vai no boleto e na nota: o mesmo de ``tomador_do_cliente`` (principal; senão o
    comercial; senão o primeiro)."""
    return execute_query(
        'SELECT id, tipo, cep, logradouro, numero, complemento, bairro, cidade, estado FROM enderecos_clientes '
        " WHERE cliente_id = %s ORDER BY principal DESC, (tipo = 'COMERCIAL') DESC, id LIMIT 1",
        (cliente_id,), fetch=True, fetch_one=True) or {}


def faltas_do_endereco(e):
    """O que falta para o endereço inteiro do boleto. Lista vazia = está inteiro."""
    if not e:
        return ['endereço']
    f = []
    cep = _dig(e.get('cep'))
    if not cep:
        f.append('CEP')
    elif len(cep) != 8:
        f.append('CEP com 8 números (o gravado tem %d: %s)' % (len(cep), e.get('cep')))
    if not (e.get('logradouro') or '').strip():
        f.append('rua')
    if not (e.get('numero') or '').strip():
        f.append('número (ou S/N)')
    if not (e.get('bairro') or '').strip():
        f.append('bairro')
    if not (e.get('cidade') or '').strip():
        f.append('cidade')
    if len((e.get('estado') or '').strip()) != 2:
        f.append('UF')
    return f


def endereco_txt(e):
    if not e:
        return ''
    rua = ', '.join(x for x in [e.get('logradouro'), e.get('numero')] if x)
    cid = '/'.join(x for x in [e.get('cidade'), e.get('estado')] if x)
    return ' · '.join(x for x in [rua, e.get('bairro'), cid, ('CEP ' + e['cep']) if e.get('cep') else ''] if x)


def situacao(cliente_id):
    """A foto do cadastro para a cobrança: {'pendencias': [{chave, titulo, texto, ancora}],
    'ok': [{chave, titulo, texto}], 'emails': [...], 'telefones': [...], 'endereco': {...}, 'nome': ...}.
    'pendencias' vazio = pode cobrar."""
    from utils.cobranca_email import emails_do_cliente
    nome = nome_do_cliente(cliente_id)
    emails, falso = emails_do_cliente(cliente_id)
    fones = telefones_do_cliente(cliente_id)
    end = endereco_do_cliente(cliente_id)
    faltas = faltas_do_endereco(end)
    pend, ok = [], []
    if emails:
        ok.append({'chave': 'email', 'titulo': TITULOS['email'],
                   'texto': ', '.join(e['email'] for e in emails[:3]) + (' e mais %d' % (len(emails) - 3) if len(emails) > 3 else '')})
    else:
        pend.append({'chave': 'email', 'titulo': TITULOS['email'], 'ancora': ANCORAS['email'],
                     'texto': 'nenhum contato com e-mail%s; é por ele que o boleto chega'
                              % ((' (o e-mail do cadastro, %s, não é de verdade)' % falso) if falso else '')})
    if fones:
        t = fones[0]
        ok.append({'chave': 'telefone', 'titulo': TITULOS['telefone'],
                   'texto': t['fmt'] + (' · ' + t['nome'].split(' ')[0] if t['nome'] else '') + (' e mais %d' % (len(fones) - 1) if len(fones) > 1 else '')})
    else:
        pend.append({'chave': 'telefone', 'titulo': TITULOS['telefone'], 'ancora': ANCORAS['telefone'],
                     'texto': 'nenhum contato com celular ou telefone que valha (DDD + número)'})
    if faltas:
        pend.append({'chave': 'endereco', 'titulo': TITULOS['endereco'], 'ancora': ANCORAS['endereco'],
                     'texto': ('falta ' + ', '.join(faltas)) if end else 'nenhum endereço no cadastro',
                     'atual': endereco_txt(end)})
    else:
        ok.append({'chave': 'endereco', 'titulo': TITULOS['endereco'], 'texto': endereco_txt(end)})
    return {'nome': nome, 'pendencias': pend, 'ok': ok, 'emails': emails, 'falso': falso,
            'telefones': fones, 'endereco': end}


def pendencias(cliente_id):
    """Só a lista do que falta (vazia = pode cobrar)."""
    return situacao(cliente_id)['pendencias']


def frase(cliente_id, pend=None, nome=None):
    """A frase para a tela, inteira e sem jargão: o que falta e onde resolver."""
    if pend is None:
        pend = pendencias(cliente_id)
    if not pend:
        return ''
    nome = nome or nome_do_cliente(cliente_id)
    partes = ['%s (%s)' % (p['titulo'].lower(), p['texto']) for p in pend]
    return ('%s não tem no cadastro: %s. Sem isso o boleto não sai do banco e a cobrança não chega: '
            'complete o cadastro (Clientes/Avulsos › ficha) e volte aqui.' % (nome, '; '.join(partes)))


def exigir(cliente_ids, complemento=''):
    """Levanta ValueError com a frase da primeira empresa com pendência (para as caixas de pedido)."""
    vistos = set()
    for cid in cliente_ids:
        if not cid or cid in vistos:
            continue
        vistos.add(cid)
        pend = pendencias(cid)
        if pend:
            raise ValueError(frase(cid, pend) + ((' ' + complemento) if complemento else ''))
