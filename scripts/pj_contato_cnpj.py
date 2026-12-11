# -*- coding: utf-8 -*-
"""Contato da empresa (CNPJ) = o que está na Receita (09/12/2026, Anderson: "Puxar o que o CNPJ tem no
CONTATO DA EMPRESA (CNPJ) e esse campo ficar inalterado").

Para cada pessoa jurídica ativa consulta a Receita (BrasilAPI + ReceitaWS para o e-mail) e compara com
e-mail, telefone e celular gravados em `clientes`. Sem --aplicar só grava o relatório (JSON) e não mexe
em nada. Com --aplicar grava o que a Receita tem, com auditoria por cadastro e backup do antes no JSON.

Nenhum telefone se perde: o numero que esta no cadastro, nao esta na Receita e nao esta em nenhum contato da
empresa e guardado no Contato comercial (contato principal ativo, ou o primeiro ativo): no telefone/celular
do contato se estiver vazio, senao como celular a mais (contatos_meios). Empresa SEM contato ativo e pulada e
listada: a equipe faz o contato comercial primeiro e roda de novo.

A ReceitaWS aceita 3 consultas por minuto: o passo entre consultas é de 21 s (488 empresas ~ 3 h).
O relatório é retomável: quem já está nele não é consultado de novo.

    python scripts/pj_contato_cnpj.py --saida relatorio.json            # só levantar
    python scripts/pj_contato_cnpj.py --saida relatorio.json --aplicar  # gravar o que a Receita tem
"""
import argparse, json, os, re, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from dotenv import load_dotenv; load_dotenv()
from utils.db_helper import execute_query as q
from utils import cnpj_receita as RF

_D = lambda v: re.sub(r'\D', '', v or '')


def fmt_fone(d):
    d = _D(d)
    if len(d) == 11: return '(%s) %s-%s' % (d[:2], d[2:7], d[7:])
    if len(d) == 10: return '(%s) %s-%s' % (d[:2], d[2:6], d[6:])
    return ''


def fone_ok(d):
    d = _D(d)
    return len(d) in (10, 11) and d[:2] != '00' and d[2] != '0' and len(set(d[2:])) > 1


def levantar(saida, passo):
    rel = json.load(open(saida, encoding='utf-8')) if os.path.exists(saida) else {}
    rows = q("SELECT id, numero_cliente, cpf_cnpj, nome_razao_social, email, telefone, celular FROM clientes "
             "WHERE tipo_pessoa = 'PJ' AND situacao = 'ATIVO' ORDER BY id", fetch=True) or []
    rows = [r for r in rows if len(_D(r['cpf_cnpj'])) == 14]
    faltam = [r for r in rows if str(r['id']) not in rel]
    print('PJ ativas: %d · já levantadas: %d · faltam: %d' % (len(rows), len(rows) - len(faltam), len(faltam)), flush=True)
    for i, r in enumerate(faltam, 1):
        cnpj = _D(r['cpf_cnpj'])
        item = {'id': r['id'], 'numero': r['numero_cliente'], 'cnpj': cnpj,
                'atual': {'email': (r['email'] or '').strip().lower(), 'telefone': r['telefone'] or '', 'celular': r['celular'] or ''}}
        try:
            d, fonte = RF.consultar(cnpj, completar=True)
            tel1, tel2 = _D(d.get('ddd_telefone_1')), _D(d.get('ddd_telefone_2'))
            if tel2 == tel1:  # a Receita repete o mesmo numero nos dois campos: o segundo nao existe
                tel2 = ''
            item['fonte'] = fonte
            item['receita'] = {'email': (d.get('email') or '').strip().lower(),
                               'telefone': fmt_fone(tel1) if fone_ok(tel1) else '',
                               'celular': fmt_fone(tel2) if fone_ok(tel2) else ''}
            # o e-mail só vem pela ReceitaWS: se ela não respondeu, o e-mail não foi conferido
            item['email_conferido'] = 'receitaws' in fonte
        except RF.CnpjNaoEncontrado:
            item['erro'] = 'CNPJ não encontrado na Receita'
        except Exception as e:
            item['erro'] = 'fonte indisponível: %s' % str(e)[:160]
        rel[str(r['id'])] = item
        json.dump(rel, open(saida, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
        print('%4d/%d  %s  %s' % (i, len(faltam), r['numero_cliente'] or '-', ('ERRO ' + item['erro']) if item.get('erro') else item['fonte']), flush=True)
        if i < len(faltam):
            time.sleep(passo)
    return rel


def resumo(rel):
    muda, igual, erro, sem_email_conf = [], 0, 0, 0
    for it in rel.values():
        if it.get('erro'):
            erro += 1; continue
        a, rc = it['atual'], it['receita']
        dif = {}
        if it.get('email_conferido') and a['email'] != rc['email']:
            dif['email'] = (a['email'], rc['email'])
        if not it.get('email_conferido'):
            sem_email_conf += 1
        for k in ('telefone', 'celular'):
            if _D(a[k]) != _D(rc[k]):
                dif[k] = (a[k], rc[k])
        if dif:
            muda.append((it, dif))
        else:
            igual += 1
    print('\nIguais à Receita: %d · mudam: %d · sem resposta: %d · e-mail não conferido (ReceitaWS calada): %d'
          % (igual, len(muda), erro, sem_email_conf))
    n_em = sum(1 for _, d in muda if 'email' in d); n_tel = sum(1 for _, d in muda if 'telefone' in d or 'celular' in d)
    print('   mudam o e-mail: %d · mudam telefone/celular: %d' % (n_em, n_tel))
    print('   e-mail fica VAZIO (a Receita não tem): %d' % sum(1 for _, d in muda if 'email' in d and not d['email'][1]))
    resg = resgates(muda)
    sem = [i for i, (_, c) in resg.items() if c is None]
    print('   números do cadastro que sairiam e não estão em contato: %d (vão para o Contato comercial) · empresas sem contato ativo (puladas): %d'
          % (sum(len(v[0]) for v in resg.values()), len(sem)))
    return muda


def resgates(muda):
    """Para cada empresa que muda: os numeros do cadastro que sairiam e nao estao em nenhum contato, e o
    contato que vai guarda-los (None = a empresa nao tem contato ativo)."""
    ids = [it['id'] for it, _ in muda]
    if not ids:
        return {}
    ph = ','.join(['%s'] * len(ids))
    tem, destino = {}, {}
    for c in q('SELECT id, cliente_id, nome, telefone, celular, principal FROM contatos_clientes WHERE ativo = 1 '
               'AND cliente_id IN (%s) ORDER BY principal DESC, id' % ph, tuple(ids), fetch=True) or []:
        s = tem.setdefault(c['cliente_id'], set()); s.add(_D(c['telefone'])); s.add(_D(c['celular']))
        destino.setdefault(c['cliente_id'], c)
    for m in q('SELECT c.cliente_id, m.valor FROM contatos_meios m JOIN contatos_clientes c ON c.id = m.contato_id '
               "WHERE m.tipo = 'CELULAR' AND c.cliente_id IN (%s)" % ph, tuple(ids), fetch=True) or []:
        tem.setdefault(m['cliente_id'], set()).add(_D(m['valor']))
    out = {}
    for it, dif in muda:
        rc = {_D(it['receita']['telefone']), _D(it['receita']['celular'])}
        nums = []
        for k in ('telefone', 'celular'):
            x = _D(it['atual'][k])
            if x and fone_ok(x) and x not in rc and x not in tem.get(it['id'], set()) and x not in nums:
                nums.append(x)
        if nums:
            out[it['id']] = (nums, destino.get(it['id']))
    return out


def aplicar(muda):
    from utils.atividade import registrar_agente
    adm = q("SELECT id, nome, login FROM usuarios WHERE tipo_usuario = 'ADMIN' AND situacao = 'ATIVO' ORDER BY id LIMIT 1", fetch=True, fetch_one=True)
    resg = resgates(muda)
    pulados = [it for it, _ in muda if it['id'] in resg and resg[it['id']][1] is None]
    n = n_resg = 0
    for it, dif in muda:
        if it['id'] in resg:
            nums, c = resg[it['id']]
            if c is None:
                continue
            for x in nums:  # guarda no Contato comercial antes de a Receita entrar no cadastro
                fixo = len(x) == 10 or x[2] != '9'
                if fixo and not _D(c['telefone']):
                    q('UPDATE contatos_clientes SET telefone = %s WHERE id = %s', (fmt_fone(x), c['id']), fetch=False); c['telefone'] = x; onde = 'telefone'
                elif not _D(c['celular']):
                    q('UPDATE contatos_clientes SET celular = %s WHERE id = %s', (fmt_fone(x), c['id']), fetch=False); c['celular'] = x; onde = 'celular'
                else:
                    q("INSERT IGNORE INTO contatos_meios (contato_id, tipo, valor) VALUES (%s, 'CELULAR', %s)", (c['id'], fmt_fone(x)), fetch=False); onde = 'celular a mais'
                registrar_agente('escrita.alterou_contato', 'cadastros', adm['id'], adm['nome'], adm.get('login'),
                                 tabela='contatos_clientes', registro_id=c['id'],
                                 depois={onde: fmt_fone(x), 'cliente_id': it['id'], 'contato': c['nome'],
                                         'origem': 'script pj_contato_cnpj: numero do cadastro guardado no Contato comercial'})
                n_resg += 1
        sets = {k: (v[1] or None) for k, v in dif.items()}
        q('UPDATE clientes SET ' + ', '.join('%s = %%s' % k for k in sets) + ', alterado_em = NOW() WHERE id = %s',
          tuple(sets.values()) + (it['id'],), fetch=False)
        registrar_agente('escrita.alterou_cliente', 'cadastros', adm['id'], adm['nome'], adm.get('login'),
                         tabela='clientes', registro_id=it['id'],
                         depois=dict({k: v[1] for k, v in dif.items()}, antes={k: v[0] for k, v in dif.items()},
                                     origem='script pj_contato_cnpj: contato do CNPJ pela Receita', fonte=it.get('fonte')))
        n += 1
    print('Gravados: %d · numeros guardados no Contato comercial: %d · pulados (sem contato ativo): %d' % (n, n_resg, len(pulados)))
    for it in pulados:
        print('   pulado n. %s: faca o Contato comercial e rode de novo' % (it['numero'] or it['id']))


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--saida', required=True)
    ap.add_argument('--passo', type=float, default=21)
    ap.add_argument('--aplicar', action='store_true')
    ap.add_argument('--so-resumo', action='store_true')
    a = ap.parse_args()
    rel = json.load(open(a.saida, encoding='utf-8')) if a.so_resumo else levantar(a.saida, a.passo)
    muda = resumo(rel)
    if a.aplicar:
        aplicar(muda)
