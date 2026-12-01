# -*- coding: utf-8 -*-
"""Orçamentos: entrada + restante a combinar (01/12/2026).

Anderson: "quando o cliente vai pagar uma parte na hora e o restante não tem uma data, seria a combinar para pagar em
2, 3 ou mais vezes, como o serviço for sendo liberado... a entrada é de 5000,00 e o restante à combinar".

- com_orcamentos.entrada_valor DECIMAL(12,2) NULL: valor da entrada; NULL = orçamento comum (à vista ou em parcelas).
- com_orcamentos.entrada_vencimento DATE NULL: quando a entrada vence.

As partes cobradas depois são lançamentos em fin_lancamentos com orcamento_id (coluna que já existe).

    python migrations/migracao_24_orcamento_entrada.py --apply
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config                                       # noqa: E402,F401
from utils.db_helper import execute_query           # noqa: E402


def _coluna(tabela, coluna):
    return execute_query("""SELECT COLUMN_TYPE AS tipo FROM INFORMATION_SCHEMA.COLUMNS
                             WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND COLUMN_NAME = %s""", (tabela, coluna), fetch=True, fetch_one=True)


def aplicar(so_ver=False):
    for tabela, col, ddl in (
            ('com_orcamentos', 'entrada_valor', "ALTER TABLE com_orcamentos ADD COLUMN entrada_valor DECIMAL(12,2) NULL COMMENT 'entrada + restante a combinar: valor da entrada' AFTER parcelas"),
            ('com_orcamentos', 'entrada_vencimento', "ALTER TABLE com_orcamentos ADD COLUMN entrada_vencimento DATE NULL COMMENT 'quando a entrada vence' AFTER entrada_valor")):
        if _coluna(tabela, col):
            print('  %s.%s ja existe' % (tabela, col)); continue
        print('  %s %s.%s' % ('criaria' if so_ver else 'criando', tabela, col))
        if not so_ver:
            execute_query(ddl, fetch=False); print('  ok')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--apply', action='store_true', help='aplica (sem isso, so mostra o que faria)')
    a = ap.parse_args()
    print('migracao 24: entrada + restante a combinar no orcamento%s' % ('' if a.apply else ' (so olhando)'))
    aplicar(so_ver=not a.apply)


if __name__ == '__main__':
    main()
