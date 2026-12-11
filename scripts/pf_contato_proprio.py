# -*- coding: utf-8 -*-
"""Pessoa física: o Contato comercial é o único lugar (09/12/2026, Anderson: "Só ter o CONTATO COMERCIAL, está
sendo inútil o CONTATO DA PESSOA"). Quem foi cadastrado antes tem celular, telefone e e-mail só em `clientes`,
sem nenhum contato. Este script cria, para cada pessoa física ativa SEM contato ativo, o contato com o nome
dela (principal, recebe de todos os departamentos) a partir do que está no cadastro. Nada é apagado.

    python scripts/pf_contato_proprio.py            # só mostra o que faria
    python scripts/pf_contato_proprio.py --aplicar  # grava
"""
import argparse, os, re, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from dotenv import load_dotenv; load_dotenv()
from utils.db_helper import execute_query as q
from models.contato_cliente import ContatoCliente

_D = lambda v: re.sub(r'\D', '', v or '')


def fone_ok(v):
    d = _D(v)
    return len(d) in (10, 11) and d[:2] != '00' and d[2] != '0' and len(set(d[2:])) > 1


def main(aplicar):
    rows = q("""SELECT c.id, c.numero_cliente, c.nome_razao_social, c.celular, c.telefone, c.email
                  FROM clientes c
                 WHERE c.tipo_pessoa = 'PF' AND c.situacao = 'ATIVO'
                   AND (COALESCE(c.celular, '') <> '' OR COALESCE(c.telefone, '') <> '' OR COALESCE(c.email, '') <> '')
                   AND NOT EXISTS (SELECT 1 FROM contatos_clientes k WHERE k.cliente_id = c.id AND COALESCE(k.ativo, 1) = 1)
                 ORDER BY c.id""", fetch=True) or []
    deps = [d['id'] for d in ContatoCliente.departamentos_disponiveis()]
    print('Pessoas físicas ativas sem contato e com celular/telefone/e-mail no cadastro: %d' % len(rows))
    sem_cel = [r for r in rows if not fone_ok(r['celular'])]
    print('   delas, sem celular válido (o contato nasce sem celular e a ficha mostra "sem celular"): %d' % len(sem_cel))
    n = 0
    for r in rows:
        nome = ' '.join((r['nome_razao_social'] or '').split()).upper()
        if not nome:
            continue
        dados = {'nome': nome, 'celular': r['celular'] if fone_ok(r['celular']) else None,
                 'telefone': r['telefone'] if fone_ok(r['telefone']) else None,
                 'email': (r['email'] or '').strip().lower()[:255] or None}
        if not aplicar:
            continue
        cid = ContatoCliente.create(cliente_id=r['id'], cargo=None, principal=True, ativo=True, departamentos=deps, **dados)
        if cid:
            n += 1
    print(('Gravados: %d contatos.' % n) if aplicar else 'Nada gravado (rode com --aplicar).')


if __name__ == '__main__':
    ap = argparse.ArgumentParser(); ap.add_argument('--aplicar', action='store_true')
    main(ap.parse_args().aplicar)
