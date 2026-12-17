# -*- coding: utf-8 -*-
"""DP › Admissões (16/12/2026): a ficha de admissão que o cliente preenche pelo link da empresa, e a tela do DP.

Dois blueprints:
  * ``admissao``      — PÚBLICO, ``/a/<token>``: o cliente abre pelo WhatsApp/e-mail, preenche, anexa e acompanha.
                        Entra em BLUEPRINTS_PUBLICOS (utils/acesso.py); o token da empresa é a chave.
  * ``dp_admissoes``  — ``/dp/admissoes``: lista, ficha, links das empresas. Permissões dp.admissoes(.incluir/.alterar/.excluir).

Regras em utils/dp_admissoes.py.
"""
import logging
import re

from flask import Blueprint, Response, abort, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from utils import dp_admissoes as ADM
from utils.atividade import registrar
from utils.auth_helper import permission_required

logger = logging.getLogger(__name__)

admissao = Blueprint('admissao', __name__)
dp_admissoes = Blueprint('dp_admissoes', __name__, url_prefix='/dp/admissoes')


def _nome_curto(nome):
    p = (nome or '').split()
    return ' '.join(p[:2]) if p else ''


# ===========================================================================
# PÚBLICO — /a/<token>
# ===========================================================================
def _link_ou_404(token):
    l = ADM.link_por_token(token)
    if not l:
        abort(404)
    return l


def _ficha_do_link(l, aid):
    a = ADM.get(aid)
    if not a or a['cliente_id'] != l['cliente_id']:
        abort(404)
    return a


@admissao.route('/a/<token>')
def pagina(token):
    l = _link_ou_404(token)
    ADM.link_registrar_acesso(l['id'])
    fichas = [a for a in ADM.listar(cliente_id=l['cliente_id'], dias_fechadas=30)]
    return render_template('dp/admissao_publica.html', l=l, token=token, estado='nova', a=None, fichas=fichas,
                           DOCS=ADM.DOCS, DIAS=ADM.DIAS)


@admissao.route('/a/<token>/f/<int:aid>')
def ficha(token, aid):
    l = _link_ou_404(token)
    a = _ficha_do_link(l, aid)
    return render_template('dp/admissao_publica.html', l=l, token=token, estado='recibo', a=a, fichas=[],
                           DOCS=ADM.DOCS, DIAS=ADM.DIAS)


@admissao.route('/a/<token>/enviar', methods=['POST'])
def enviar(token):
    l = _link_ou_404(token)
    try:
        campos = ADM.campos_da_ficha(request.form)
        if not (campos.get('enviado_nome') and (campos.get('enviado_whats') or campos.get('enviado_email'))):
            raise ValueError('Diga quem está enviando e um WhatsApp ou e-mail para contato.')
        aid = ADM.criar(l['cliente_id'], campos, link_id=l['id'], origem='link', por=campos.get('enviado_nome'))
    except ValueError as e:
        return jsonify(ok=False, erro=str(e)), 400
    return jsonify(ok=True, id=aid, url=url_for('admissao.ficha', token=token, aid=aid))


@admissao.route('/a/<token>/f/<int:aid>/doc', methods=['POST'])
def doc(token, aid):
    l = _link_ou_404(token)
    a = _ficha_do_link(l, aid)
    f = request.files.get('arquivo')
    tipo = request.form.get('tipo') or ''
    if not f or not f.filename:
        return jsonify(ok=False, erro='Escolha o arquivo.'), 400
    try:
        r = ADM.doc_adicionar(a, tipo, f.filename, f.read(), f.mimetype, por_cliente=True, por=a.get('enviado_nome'))
    except ValueError as e:
        return jsonify(ok=False, erro=str(e)), 400
    return jsonify(ok=True, doc=r)


@admissao.route('/a/<token>/f/<int:aid>/naotem', methods=['POST'])
def naotem(token, aid):
    l = _link_ou_404(token)
    a = _ficha_do_link(l, aid)
    tipo = request.form.get('tipo') or ''
    try:
        if request.form.get('desfazer'):
            ADM.doc_desmarcar_nao_tem(a, tipo, por=a.get('enviado_nome'))
        else:
            ADM.doc_nao_tem(a, tipo, por=a.get('enviado_nome'))
    except ValueError as e:
        return jsonify(ok=False, erro=str(e)), 400
    return jsonify(ok=True)


@admissao.route('/a/<token>/f/<int:aid>/concluir', methods=['POST'])
def concluir(token, aid):
    """O cliente terminou a leva de anexos: avisa o DP uma vez só (não a cada arquivo)."""
    l = _link_ou_404(token)
    a = _ficha_do_link(l, aid)
    novo = request.form.get('nova') == '1'
    ADM.avisar_dp(a['id'], 'Ficha nova' if novo else 'Chegaram documentos',
                  'Ficha de admissão enviada pelo cliente' if novo else 'O cliente mandou mais documentos')
    return jsonify(ok=True)


# ===========================================================================
# DP — /dp/admissoes
# ===========================================================================
@dp_admissoes.route('/')
@login_required
@permission_required('dp.admissoes')
def index():
    fichas = ADM.listar()
    return render_template('dp/admissoes.html', fichas=fichas, kpi=ADM.kpis(fichas), DOCS=ADM.DOCS, FASES=ADM.FASES,
                           nome_curto=_nome_curto)


@dp_admissoes.route('/<int:aid>')
@login_required
@permission_required('dp.admissoes')
def detalhe(aid):
    a = ADM.get(aid)
    if not a:
        abort(404)
    if not a.get('visto_em'):
        ADM.marcar_visto(aid, current_user.id)
        a = ADM.get(aid)
    link = ADM.link_por_cliente(a['cliente_id'])
    tok = link['token'] if link else None
    wa_cobrar = ADM.wa_link(a.get('enviado_whats'), ADM.texto_whatsapp_cobranca(a, tok)) if tok else None
    return render_template('dp/admissao.html', a=a, eventos=ADM.eventos(aid), link=link, link_url=ADM.link_url(tok) if tok else None,
                           wa_cobrar=wa_cobrar, DOCS=ADM.DOCS, DIAS=ADM.DIAS, FASES=ADM.FASES, nome_curto=_nome_curto)


@dp_admissoes.route('/nova', methods=['POST'])
@login_required
@permission_required('dp.admissoes')
def nova():
    """O DP abre a ficha à mão (cliente mandou por e-mail/WhatsApp, fora do link)."""
    try:
        cid = int(request.form.get('cliente_id') or 0)
        if not cid:
            raise ValueError('Escolha a empresa.')
        campos = ADM.campos_da_ficha(request.form)
        aid = ADM.criar(cid, campos, origem='dp', usuario_id=current_user.id, por=_nome_curto(current_user.nome))
        ADM.marcar_visto(aid, current_user.id)
        ADM.assumir(aid, current_user.id, _nome_curto(current_user.nome))
    except ValueError as e:
        if _json():
            return jsonify(ok=False, erro=str(e)), 400
        flash(str(e), 'warning')
        return redirect(url_for('dp_admissoes.index'))
    registrar('escrita.admissao_criada', 'dp', tabela='dp_admissoes', registro_id=aid, depois={'cliente_id': cid, 'origem': 'dp'})
    if _json():
        return jsonify(ok=True, id=aid, url=url_for('dp_admissoes.detalhe', aid=aid))
    return redirect(url_for('dp_admissoes.detalhe', aid=aid))


@dp_admissoes.route('/<int:aid>/salvar', methods=['POST'])
@login_required
@permission_required('dp.admissoes')
def salvar(aid):
    a = ADM.get(aid) or abort(404)
    try:
        campos = ADM.campos_da_ficha(request.form, so_presentes=True)
        mudou = ADM.atualizar(aid, campos, usuario_id=current_user.id, por=_nome_curto(current_user.nome))
    except ValueError as e:
        return jsonify(ok=False, erro=str(e)), 400
    if mudou:
        registrar('escrita.admissao_alterada', 'dp', tabela='dp_admissoes', registro_id=aid, depois={'campos': mudou})
    return jsonify(ok=True, mudou=mudou)


@dp_admissoes.route('/<int:aid>/assumir', methods=['POST'])
@login_required
@permission_required('dp.admissoes')
def assumir(aid):
    ADM.get(aid) or abort(404)
    ADM.assumir(aid, current_user.id, _nome_curto(current_user.nome))
    return jsonify(ok=True, nome=_nome_curto(current_user.nome))


@dp_admissoes.route('/<int:aid>/cobrar', methods=['POST'])
@login_required
@permission_required('dp.admissoes')
def cobrar(aid):
    """Marca que cobrou e devolve o link do WhatsApp (o navegador abre a conversa)."""
    a = ADM.get(aid) or abort(404)
    link = ADM.link_por_cliente(a['cliente_id']) or ADM.link_gerar(a['cliente_id'], current_user.id)
    ADM.marcar_cobrada(aid, current_user.id, _nome_curto(current_user.nome))
    fone = request.form.get('fone') or a.get('enviado_whats')
    return jsonify(ok=True, wa=ADM.wa_link(fone, ADM.texto_whatsapp_cobranca(a, link['token'])))


@dp_admissoes.route('/<int:aid>/registrar', methods=['POST'])
@login_required
@permission_required('dp.admissoes')
def registrar_adm(aid):
    try:
        ADM.registrar_admissao(aid, current_user.id, _nome_curto(current_user.nome), forcar=request.form.get('forcar') == '1')
    except ValueError as e:
        return jsonify(ok=False, erro=str(e)), 400
    registrar('escrita.admissao_registrada', 'dp', tabela='dp_admissoes', registro_id=aid)
    return jsonify(ok=True)


@dp_admissoes.route('/<int:aid>/reabrir', methods=['POST'])
@login_required
@permission_required('dp.admissoes')
def reabrir(aid):
    ADM.get(aid) or abort(404)
    ADM.reabrir(aid, current_user.id, _nome_curto(current_user.nome))
    registrar('escrita.admissao_reaberta', 'dp', tabela='dp_admissoes', registro_id=aid)
    return jsonify(ok=True)


@dp_admissoes.route('/<int:aid>/cancelar', methods=['POST'])
@login_required
@permission_required('dp.admissoes')
def cancelar(aid):
    ADM.get(aid) or abort(404)
    try:
        ADM.cancelar(aid, current_user.id, _nome_curto(current_user.nome), request.form.get('motivo'))
    except ValueError as e:
        return jsonify(ok=False, erro=str(e)), 400
    registrar('escrita.admissao_cancelada', 'dp', tabela='dp_admissoes', registro_id=aid, depois={'motivo': request.form.get('motivo')})
    return jsonify(ok=True)


@dp_admissoes.route('/<int:aid>/doc', methods=['POST'])
@login_required
@permission_required('dp.admissoes')
def doc_dp(aid):
    a = ADM.get(aid) or abort(404)
    f = request.files.get('arquivo')
    if not f or not f.filename:
        return jsonify(ok=False, erro='Escolha o arquivo.'), 400
    try:
        r = ADM.doc_adicionar(a, request.form.get('tipo') or '', f.filename, f.read(), f.mimetype, por_cliente=False,
                              usuario_id=current_user.id, por=_nome_curto(current_user.nome))
    except ValueError as e:
        return jsonify(ok=False, erro=str(e)), 400
    return jsonify(ok=True, doc=r)


@dp_admissoes.route('/<int:aid>/naotem', methods=['POST'])
@login_required
@permission_required('dp.admissoes')
def naotem_dp(aid):
    a = ADM.get(aid) or abort(404)
    try:
        if request.form.get('desfazer'):
            ADM.doc_desmarcar_nao_tem(a, request.form.get('tipo') or '', usuario_id=current_user.id)
        else:
            ADM.doc_nao_tem(a, request.form.get('tipo') or '', por=_nome_curto(current_user.nome), usuario_id=current_user.id)
    except ValueError as e:
        return jsonify(ok=False, erro=str(e)), 400
    return jsonify(ok=True)


@dp_admissoes.route('/doc/<int:did>/excluir', methods=['POST'])
@login_required
@permission_required('dp.admissoes')
def doc_excluir(did):
    d = ADM.doc_remover(did, por=_nome_curto(current_user.nome), usuario_id=current_user.id)
    if not d:
        abort(404)
    registrar('escrita.admissao_doc_removido', 'dp', tabela='dp_admissao_docs', registro_id=did, antes={'tipo': d['tipo'], 'arquivo': d.get('arquivo_nome')})
    return jsonify(ok=True)


@dp_admissoes.route('/doc/<int:did>')
@login_required
@permission_required('dp.admissoes')
def doc_ver(did):
    """Entrega o arquivo do Dropbox no navegador (imagem/PDF abre na aba)."""
    d = ADM._q('SELECT * FROM dp_admissao_docs WHERE id = %s', (did,), one=True)
    if not d:
        abort(404)
    conteudo = ADM.doc_bytes(d)
    if conteudo is None:
        return 'O arquivo não veio do Dropbox agora. Tente de novo em instantes.', 503
    ext = ADM.extensao(d.get('dropbox_path') or d.get('arquivo_nome') or '', d.get('mime'))
    mime = {'jpg': 'image/jpeg', 'png': 'image/png', 'pdf': 'application/pdf', 'webp': 'image/webp'}.get(ext, d.get('mime') or 'application/octet-stream')
    nome = re.sub(r'[^\w.\- ]', '_', (d.get('dropbox_path') or '').rsplit('/', 1)[-1] or f'documento-{did}.{ext}')
    disp = 'inline' if ext in ('jpg', 'png', 'pdf', 'webp') else 'attachment'
    return Response(conteudo, mimetype=mime, headers={'Content-Disposition': f'{disp}; filename="{nome}"', 'Cache-Control': 'private, max-age=600'})


@dp_admissoes.route('/links')
@login_required
@permission_required('dp.admissoes')
def links():
    busca = (request.args.get('q') or '').strip()
    return render_template('dp/admissao_links.html', empresas=ADM.links_das_empresas(busca), busca=busca, APP_URL=ADM.APP_URL,
                           texto_whats=ADM.texto_whatsapp_link, wa_link=ADM.wa_link)


@dp_admissoes.route('/links/<int:cid>/gerar', methods=['POST'])
@login_required
@permission_required('dp.admissoes')
def link_gerar(cid):
    l = ADM.link_gerar(cid, current_user.id)
    registrar('escrita.admissao_link_gerado', 'dp', tabela='dp_admissao_links', registro_id=l['id'], depois={'cliente_id': cid})
    return jsonify(ok=True, url=ADM.link_url(l['token']), token=l['token'],
                   wa=ADM.wa_link(request.form.get('fone'), ADM.texto_whatsapp_link(l['nome_razao_social'], l['token'])))


@dp_admissoes.route('/links/<int:cid>/desativar', methods=['POST'])
@login_required
@permission_required('dp.admissoes')
def link_desativar(cid):
    ADM.link_desativar(cid)
    registrar('escrita.admissao_link_desligado', 'dp', tabela='dp_admissao_links', registro_id=cid)
    return jsonify(ok=True)


@dp_admissoes.route('/<int:aid>/link', methods=['POST'])
@login_required
@permission_required('dp.admissoes')
def link_da_ficha(aid):
    """Da ficha: garante o link da empresa e devolve URL + WhatsApp de cobrança."""
    a = ADM.get(aid) or abort(404)
    l = ADM.link_gerar(a['cliente_id'], current_user.id)
    return jsonify(ok=True, url=ADM.link_url(l['token']), wa=ADM.wa_link(a.get('enviado_whats'), ADM.texto_whatsapp_cobranca(a, l['token'])))


def _json():
    return 'application/json' in (request.headers.get('Accept') or '') or request.headers.get('X-Requested-With') == 'fetch'
