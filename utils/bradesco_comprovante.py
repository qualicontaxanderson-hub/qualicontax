"""Comprovante de boleto pago pelo Bradesco Net Empresa completa a linha do extrato (09/12/2026).

Caso real: no extrato pela API, 7 boletos pagos em 07/12 vieram como "PAGTO ELETRON COBRANCA PAG COBRANCA NET
EMPRESA", sem o nome de quem recebeu. Eram boletos em nome de OUTRA pessoa (5 × R$ 263,70 da SERVOPA em nome da
PREST SERVICE, R$ 600 da LIZETE, R$ 2.800 da MARTIM IMÓVEIS em nome do ALBERT): quando o pagador do boleto não é a
empresa, o Bradesco escreve "PAG COBRANCA NET EMPRESA" no lugar do favorecido. A API nunca vai trazer esse nome.

O comprovante traz tudo, e traz o "Documento" (0002060), que é o mesmo número que a API grava em
``extrato_lancamentos.documento`` (2060). Anderson: "vamos fazendo pela API e de tempo em tempo eu mando para
_Entradas o comprovante e aí é atualizado para eu conciliar".

O que faz: o PDF (um comprovante por página, quantos quiser) cai na _ENTRADA; o cron_extrato reconhece, e cada
página acha a SUA linha pela conta + documento + data de débito + valor. A descrição passa a ser
``PAGTO ELETRON COBRANCA - NOME - CPF/CNPJ`` (+ ``- boleto em nome de FULANO`` quando o pagador não é a empresa),
que o ``ler_descricao`` já entende (nome em negrito na tela); a chave (hash_dedup) NÃO muda, então a próxima
puxada da API reconhece a linha como a mesma. SÓ o nome: não classifica nem vincula — quem confere faz isso
("só coloque o nome e eu faço o vínculo... não é para vincular direto não").

Nunca cria lançamento: comprovante sem linha (a API ainda não trouxe) fica para a próxima rodada.
"""
import logging
import re
from datetime import datetime
from decimal import Decimal

logger = logging.getLogger(__name__)

#: Marcas da página do comprovante do Net Empresa.
_MARCAS = ('Comprovante de Transa', 'Bradesco NET EMPRESA')

#: Só o boleto por ora (o leiaute do Pix/TED é outro e ainda não foi visto).
TIPOS_LIDOS = ('Boleto de Cobran',)


def e_comprovante(texto):
    t = texto or ''
    return all(m in t for m in _MARCAS) and 'Documento:' in t


def _linhas(texto):
    return [x.strip() for x in (texto or '').splitlines()]


def _antes(ls, rotulo):
    """O valor fica na linha ANTES do rótulo (é assim que o PDF sai). Rótulo de duas linhas
    ('Razão Social' + 'Beneficiário:') casa pela sequência inteira."""
    partes = rotulo.split('\n')
    for i in range(1, len(ls) - len(partes) + 1):
        if all(ls[i + k] == partes[k] for k in range(len(partes))):
            v = ls[i - 1].strip()
            return '' if v.lower().startswith('não informado') or v.lower().startswith('nao informado') else v
    return ''


def _valor(txt):
    m = re.search(r'([\d.]+,\d{2})', txt or '')
    return Decimal(m.group(1).replace('.', '').replace(',', '.')) if m else None


def _data(txt):
    m = re.search(r'(\d{2})/(\d{2})/(\d{4})', txt or '')
    return datetime(int(m.group(3)), int(m.group(2)), int(m.group(1))).date() if m else None


def doc_formatado(bruto):
    """'076.515.071/0001-99' (o Bradesco põe um zero a mais) -> '76.515.071/0001-99'; CPF -> 000.000.000-00."""
    d = re.sub(r'\D', '', bruto or '')
    if '/' in (bruto or '') and len(d) >= 14:
        d = d[-14:]
        return f'{d[:2]}.{d[2:5]}.{d[5:8]}/{d[8:12]}-{d[12:]}'
    if len(d) >= 11 and '/' not in (bruto or ''):
        d = d[-11:]
        return f'{d[:3]}.{d[3:6]}.{d[6:9]}-{d[9:]}'
    return ''


def ler_pagina(texto):
    """Um comprovante (uma página) -> dict, ou None se não for boleto do Net Empresa."""
    if not e_comprovante(texto):
        return None
    ls = _linhas(texto)
    tipo = next((x for x in ls if x.startswith(TIPOS_LIDOS)), None)
    m_doc = re.search(r'(\d{4,})\s*\nDocumento:', texto)
    m_conta = re.search(r'Ag[êe]ncia:\s*(\d+)\s*\|\s*Conta:\s*([\d-]+)', texto)
    m_emp = re.search(r'\|\s*CNPJ:\s*([\d./-]+)\s*\nEmpresa:', texto)
    c = {
        'tipo': tipo or '',
        'documento': (m_doc.group(1) if m_doc else '').lstrip('0'),
        'agencia': m_conta.group(1) if m_conta else '',
        'conta': m_conta.group(2) if m_conta else '',
        'empresa_doc': re.sub(r'\D', '', m_emp.group(1))[-14:] if m_emp else '',
        'data': _data(_antes(ls, 'Data de débito:')),
        'valor': _valor(_antes(ls, 'Valor total:')),
        'vencimento': _data(_antes(ls, 'Data de vencimento:')),
        'beneficiario': _antes(ls, 'Razão Social\nBeneficiário:'),
        'beneficiario_doc': _antes(ls, 'CPF/CNPJ Beneficiário:'),
        'final': _antes(ls, 'Razão Social\nBeneficiário Final:'),
        'final_doc': _antes(ls, 'CPF/CNPJ Beneficiário\nFinal:'),
        'pagador': _antes(ls, 'Nome do Pagador:'),
        'pagador_doc': _antes(ls, 'CPF/CNPJ do Pagador:'),
        'descricao': _antes(ls, 'Descrição:'),
    }
    return c


def ler(paginas):
    """Texto das páginas -> {'comprovantes': [...], 'outros': n (páginas que não são boleto)}."""
    comps, outros = [], 0
    for t in paginas:
        c = ler_pagina(t)
        if c and c['tipo'] and c['documento'] and c['data'] and c['valor']:
            comps.append(c)
        else:
            outros += 1
    return {'comprovantes': comps, 'outros': outros, 'banco_id': '237', 'banco': 'Bradesco'}


def quem_recebeu(c):
    """(nome, documento formatado): o beneficiário FINAL quando o boleto passa por um intermediário
    (PagSeguro → GABRIEL MENDES SILVA), senão o beneficiário."""
    if c.get('final') and doc_formatado(c.get('final_doc')):
        return c['final'], doc_formatado(c['final_doc'])
    return c.get('beneficiario') or '', doc_formatado(c.get('beneficiario_doc'))


def intermediario(c):
    """'PagSeguro Internet I.P. S.A.' quando quem recebeu de fato é o beneficiário final; senão ''."""
    if not (c.get('final') and doc_formatado(c.get('final_doc'))):
        return ''
    if doc_formatado(c.get('final_doc')) == doc_formatado(c.get('beneficiario_doc')):
        return ''
    return c.get('beneficiario') or ''


def nova_descricao(desc_atual, c):
    """'PAGTO ELETRON COBRANCA PAG COBRANCA NET EMPRESA' + comprovante ->
    'PAGTO ELETRON COBRANCA - SERVOPA ADM DE CONSORCIOS LTDA - 76.515.071/0001-99 - boleto em nome de PREST ...'"""
    from models.extrato_lancamento import ExtratoLancamento
    nome, doc = quem_recebeu(c)
    if not nome:
        return None
    base = re.sub(r'\s+', ' ', ExtratoLancamento.corrigir_acento(desc_atual or '')).strip()
    q = ExtratoLancamento.ler_descricao(base)
    if q.get('nome') and not q.get('doc'):
        base = q['antes']                       # 'PAGTO ELETRON COBRANCA' (o nome cortado do banco sai)
    m = re.match(r'^(PAGTO\s+ELETRON\s+COBRANCA(?:\s+\d{10,})?)', base, re.I)
    if m:
        base = m.group(1)
    nova = f'{base} - {nome}' + (f' - {doc}' if doc else '')
    via = intermediario(c)
    if via:
        nova += f' - via {via}'               # a memorização antiga ("MERCADO PAGO", "PAGSEGURO") continua casando
    pag = re.sub(r'\D', '', c.get('pagador_doc') or '')[-14:]
    if c.get('pagador') and pag and pag != c.get('empresa_doc'):
        nova += f" - boleto em nome de {c['pagador']}"
    return nova[:500]


def aplicar(lidos, dry=False):
    """Completa a descrição das linhas do extrato. Devolve {'completados': [...], 'ja_estavam': n,
    'sem_linha': [...]}. Nunca cria lançamento, nunca classifica."""
    from utils.db_helper import execute_query as q
    from utils.extrato_ingest import mesma_conta
    feitos, sem_linha, ja = [], [], 0
    for c in lidos.get('comprovantes') or []:
        rows = q("""SELECT id, empresa_id, conta, descricao, categoria_id FROM extrato_lancamentos
                     WHERE data = %s AND valor = %s
                       AND TRIM(LEADING '0' FROM COALESCE(documento, '')) = %s
                     ORDER BY id""", (c['data'], -c['valor'], c['documento']), fetch=True) or []
        rows = [r for r in rows if mesma_conta(r['conta'], c['conta'])]
        if not rows:
            sem_linha.append(c)
            continue
        r = rows[0]
        nova = nova_descricao(r['descricao'], c)
        if not nova or nova == (r['descricao'] or '').strip():
            ja += 1
            continue
        if not dry:
            q('UPDATE extrato_lancamentos SET descricao = %s WHERE id = %s', (nova, r['id']))
        feitos.append({'id': r['id'], 'empresa_id': r['empresa_id'], 'documento': c['documento'],
                       'valor': str(c['valor']), 'data': str(c['data']), 'antes': r['descricao'], 'depois': nova,
                       'ja_classificado': bool(r['categoria_id'])})
    # Só o nome: a classificação e o vínculo ficam com quem confere (Anderson, 09/12/2026: "só coloque o nome
    # e eu faço o vínculo... não é para vincular direto não"). Por isso as memorizações NÃO rodam aqui.
    if feitos:
        logger.info('[comprovante] %d linha(s) completada(s) com o nome de quem recebeu', len(feitos))
    return {'completados': feitos, 'ja_estavam': ja, 'sem_linha': sem_linha}
