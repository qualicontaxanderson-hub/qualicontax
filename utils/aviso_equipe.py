"""Aviso por e-mail para a EQUIPE: o mesmo desenho para todos (templates/emails/aviso_equipe.html).

03/12/2026 — Anderson: "Melhore os e-mails, estão horríveis esses internos". Antes cada rota mandava uma frase solta
(sem logo, sem botão). Agora: etiqueta colorida (Aprovado, Para aprovar...), título, a frase, a ficha com os dados,
o recado/motivo em destaque, "E agora?" em passos e o botão que abre a tela certa.
"""
import os
from datetime import datetime, timedelta

from jinja2 import Environment, FileSystemLoader, select_autoescape

DIAS = ('segunda-feira', 'terça-feira', 'quarta-feira', 'quinta-feira', 'sexta-feira', 'sábado', 'domingo')

_ENV = Environment(loader=FileSystemLoader(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'templates', 'emails')),
                   autoescape=select_autoescape(['html']))


def _agora():
    # O app roda em UTC no Railway (pista-app-utc-banco-brasilia): Brasília é UTC-3 fixo.
    return datetime.utcnow() - timedelta(hours=3)


def montar(titulo, frase, campos=(), etiqueta=None, tom='g', destaque=None, passos=(), botao=None):
    """(html, texto).

    ``campos``: [(rótulo, valor)] da ficha; vazios ficam de fora.
    ``tom``: g verde, a amarelo, r vermelho, b azul, n cinza (etiqueta e destaque).
    ``destaque``: (título, texto), ex.: ('Motivo', '...').
    ``botao``: (rótulo, url).
    """
    h = _agora()
    campos = [(r, v) for r, v in (campos or ()) if v not in (None, '')]
    d = {'titulo': titulo, 'frase': frase, 'campos': campos, 'etiqueta': etiqueta, 'tom': tom, 'destaque': destaque,
         'passos': list(passos or ()), 'botao': botao,
         'data_txt': '%s, %s às %s' % (DIAS[h.weekday()], h.strftime('%d/%m/%Y'), h.strftime('%H:%M'))}
    html = _ENV.get_template('aviso_equipe.html').render(d=d)
    t = [titulo, '', frase]
    if campos:
        t += [''] + ['%s: %s' % (r, v) for r, v in campos]
    if destaque:
        t += ['', '%s: %s' % destaque]
    if passos:
        t += ['', 'E agora?'] + ['%d. %s' % (i, p) for i, p in enumerate(passos, 1)]
    if botao:
        t += ['', '%s: %s' % botao]
    return html, '\n'.join(t)
