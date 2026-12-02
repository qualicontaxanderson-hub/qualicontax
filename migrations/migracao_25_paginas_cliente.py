# -*- coding: utf-8 -*-
"""Cobrança de VÁRIOS honorários do mesmo cliente num link só (02/12/2026).

Anderson: "aqui eu copio só o que está selecionado; se eu quiser mandar tudo para o cliente tem que ter uma forma
de, ao clicar em Copiar texto da cobrança, dar a opção para enviar todos ou um ou outros".

fin_paginas_cliente: UM link (/h/<token>) por escolha de honorários de um cliente, no molde de fin_paginas_grupo.
A página é viva: na hora em que o cliente abre, lista os boletos ativos daqueles honorários (o que foi pago some).

    python migrations/migracao_25_paginas_cliente.py --apply
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config                                       # noqa: E402,F401
from utils.db_helper import execute_query           # noqa: E402

DDL = """
CREATE TABLE IF NOT EXISTS fin_paginas_cliente (
  id                 INT AUTO_INCREMENT PRIMARY KEY,
  cliente_id         INT NOT NULL COMMENT 'clientes.id',
  titulos            VARCHAR(600) NOT NULL COMMENT 'ids de fin_titulos escolhidos, em ordem, separados por virgula',
  token              VARCHAR(48) NOT NULL COMMENT 'codigo do link /h/<token>; so quem tem o link chega',
  criado_por         INT NULL,
  criado_em          DATETIME DEFAULT CURRENT_TIMESTAMP,
  aberto_em          DATETIME NULL COMMENT 'ultima vez que o cliente abriu a pagina',
  aberto_vezes       INT NOT NULL DEFAULT 0,
  UNIQUE KEY uq_token (token),
  KEY idx_cliente (cliente_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci"""


def tabela_existe(nome):
    return bool(execute_query('SHOW TABLES LIKE %s', (nome,), fetch=True))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--apply', action='store_true', help='aplica (sem isso, so mostra o que faria)')
    a = ap.parse_args()
    print('migracao 25: fin_paginas_cliente%s' % ('' if a.apply else ' (so olhando)'))
    if tabela_existe('fin_paginas_cliente'):
        print('  fin_paginas_cliente ja existe')
        return
    print('  %s fin_paginas_cliente' % ('criando' if a.apply else 'criaria'))
    if a.apply:
        execute_query(DDL, fetch=False)
        print('  ok')


if __name__ == '__main__':
    main()
