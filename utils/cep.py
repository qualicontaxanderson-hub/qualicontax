# -*- coding: utf-8 -*-
"""Endereço pelo CEP, com fonte reserva (19/10/2026).

Chamado do servidor do Railway, o ViaCEP falhava calado e as telas diziam "CEP
não encontrado" para CEP que existe (75602-272, Goiatuba). Agora são três
fontes em sequência — ViaCEP, BrasilAPI, OpenCEP —; se uma cair, a próxima
responde. Devolve sempre o formato do ViaCEP (logradouro, bairro, localidade,
uf), que é o que as telas já leem. CEP de cidade inteira (75600-000) vem só
com cidade e UF, e isso é o certo.
"""
import logging
import re

import requests

logger = logging.getLogger(__name__)


class CepIndisponivel(Exception):
    """Nenhuma fonte respondeu (todas fora do ar) — diferente de "não existe"."""


def _viacep(j):
    return None if j.get('erro') else j


def _brasilapi(j):
    ibge = j.get('ibge')
    return {'cep': j.get('cep'), 'logradouro': j.get('street') or '', 'bairro': j.get('neighborhood') or '',
            'localidade': j.get('city') or '', 'uf': j.get('state') or '',
            'ibge': ibge.get('city', '') if isinstance(ibge, dict) else ''}


_FONTES = (('viacep', 'https://viacep.com.br/ws/{}/json/', _viacep),
           ('brasilapi', 'https://brasilapi.com.br/api/cep/v1/{}', _brasilapi),
           ('opencep', 'https://opencep.com/v1/{}', _viacep))


def consultar(cep):
    """dict no formato ViaCEP (+ 'fonte'), None se nenhuma fonte conhece o CEP,
    ou CepIndisponivel se todas falharam."""
    d = re.sub(r'\D', '', cep or '')
    if len(d) != 8:
        return None
    falhas = 0
    for nome, url, ler in _FONTES:
        try:
            r = requests.get(url.format(d), timeout=4, headers={'User-Agent': 'Qualicontax/1.0'})
            if r.status_code in (400, 404):
                continue                      # esta fonte não conhece o CEP: tenta a próxima
            r.raise_for_status()
            dados = ler(r.json())
            if dados and (dados.get('localidade') or dados.get('logradouro')):
                return dict(dados, fonte=nome)
        except (requests.RequestException, ValueError) as e:
            falhas += 1
            logger.warning('[cep] %s falhou para %s: %s', nome, d, e)
    if falhas == len(_FONTES):
        raise CepIndisponivel(d)
    return None


# ---------------------------------------------------------------------------
# 09/12/2026 — Anderson: "não permitir que cadastrem CEP que não condiza com o município e o estado".
# Caso real: FLAVIO RODRIGUES DA MATA com CEP de 7 dígitos (6403500) em Teresina/PI; a Efí recusou o boleto.
# ---------------------------------------------------------------------------
class CepNaoConfere(ValueError):
    """CEP sem 8 números, que não existe nos Correios ou de outro município/UF."""


def _chave(v):
    import unicodedata
    t = unicodedata.normalize('NFKD', str(v or '')).encode('ascii', 'ignore').decode().upper()
    return re.sub(r'[^A-Z0-9]', '', t)


def formatar(cep):
    d = re.sub(r'\D', '', cep or '')
    return '%s-%s' % (d[:5], d[5:]) if len(d) == 8 else (cep or '')


def conferir(cep, cidade, uf):
    """Confere o CEP contra a cidade e a UF informadas. Levanta CepNaoConfere (um ValueError) quando o CEP
    não tem 8 números, não existe em nenhuma das três fontes, ou é de outro município/UF. Devolve os dados
    do CEP; devolve None quando as três fontes estavam fora do ar (aí o cadastro segue, com aviso no log —
    uma queda dos Correios não pode travar o escritório)."""
    d = re.sub(r'\D', '', cep or '')
    if not d:
        raise CepNaoConfere('Informe o CEP.')
    if len(d) != 8:
        raise CepNaoConfere('O CEP precisa ter 8 números: %s tem %d. Confira no comprovante de endereço.' % (cep, len(d)))
    try:
        r = consultar(d)
    except CepIndisponivel:
        logger.warning('[cep] conferência pulada (fontes fora do ar) para %s', d)
        return None
    if not r:
        raise CepNaoConfere('O CEP %s não existe nos Correios: confira o número.' % formatar(d))
    loc, ufc = (r.get('localidade') or '').strip(), (r.get('uf') or '').strip().upper()
    cid_ok = not loc or not (cidade or '').strip() or _chave(cidade) == _chave(loc)
    uf_ok = not ufc or not (uf or '').strip() or _chave(uf) == _chave(ufc)
    if not (cid_ok and uf_ok):
        raise CepNaoConfere('O CEP %s é de %s/%s, e o endereço diz %s/%s. Confira o CEP ou a cidade: os dois têm de bater.'
                            % (formatar(d), loc.upper() or '?', ufc or '?', (cidade or '?').upper(), (uf or '?').upper()))
    return r
