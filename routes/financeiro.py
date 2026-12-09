"""Rotas do módulo Financeiro — Recebimentos"""
import logging
from flask import Blueprint, render_template, request, redirect, url_for, flash, jsonify
from utils.auth_helper import login_required, permission_required

financeiro = Blueprint('financeiro', __name__)

try:
    from models.lancamento_recebimento import LancamentoRecebimento
    LancamentoRecebimento.ensure_tables()
except Exception:
    LancamentoRecebimento = None  # type: ignore


@financeiro.route('/financeiro/')
@permission_required('financeiro.index')
def index():
    return render_template('financeiro/index.html')


# -----------------------------------------------------------------------
# Lista de recebimentos (com filtros)
# -----------------------------------------------------------------------
@financeiro.route('/financeiro/recebimento/')
@permission_required('financeiro.recebimento')
def recebimento_index():
    """Lista lançamentos de recebimento com filtros."""
    empresa_id          = request.args.get('empresa_id')
    conta_id            = request.args.get('conta_id')
    forma_recebimento_id = request.args.get('forma_recebimento_id')
    status              = request.args.get('status')
    data_inicio         = request.args.get('data_inicio')
    data_fim            = request.args.get('data_fim')
    f_descricao         = request.args.get('f_descricao')

    lancamentos = []
    totais = {}
    empresas = []
    contas = []
    formas = []

    if LancamentoRecebimento:
        lancamentos = LancamentoRecebimento.listar(
            empresa_id=empresa_id,
            conta_id=conta_id,
            forma_recebimento_id=forma_recebimento_id,
            status=status,
            data_inicio=data_inicio,
            data_fim=data_fim,
            descricao=f_descricao,
        )
        totais  = LancamentoRecebimento.totais(empresa_id=empresa_id, conta_id=conta_id)
        empresas = LancamentoRecebimento.listar_empresas()
        contas   = LancamentoRecebimento.listar_contas(empresa_id=empresa_id)
        formas   = LancamentoRecebimento.listar_formas_recebimento()

    return render_template(
        'financeiro/recebimento.html',
        lancamentos=lancamentos,
        totais=totais,
        empresas=empresas,
        contas=contas,
        formas=formas,
        filtros=dict(
            empresa_id=empresa_id or '',
            conta_id=conta_id or '',
            forma_recebimento_id=forma_recebimento_id or '',
            status=status or '',
            data_inicio=data_inicio or '',
            data_fim=data_fim or '',
            f_descricao=f_descricao or '',
        ),
    )


# -----------------------------------------------------------------------
# Excluir lançamento único
# -----------------------------------------------------------------------
@financeiro.route('/financeiro/recebimento/<int:lancamento_id>/excluir', methods=['POST'])
@login_required
def recebimento_excluir(lancamento_id):
    """Exclui um único lançamento de recebimento."""
    if not LancamentoRecebimento:
        flash('Módulo financeiro não disponível.', 'danger')
        return redirect(url_for('financeiro.recebimento_index'))

    lancamento = LancamentoRecebimento.get_by_id(lancamento_id)
    if not lancamento:
        flash('Lançamento não encontrado.', 'danger')
        return redirect(url_for('financeiro.recebimento_index', **_preserve_filters()))

    if LancamentoRecebimento.excluir(lancamento_id):
        flash('Lançamento excluído com sucesso!', 'success')
    else:
        flash('Erro ao excluir lançamento.', 'danger')

    return redirect(url_for('financeiro.recebimento_index', **_preserve_filters()))


# -----------------------------------------------------------------------
# Excluir lançamentos em lote
# -----------------------------------------------------------------------
@financeiro.route('/financeiro/recebimento/excluir-lote', methods=['POST'])
@login_required
def recebimento_excluir_lote():
    """Exclui múltiplos lançamentos selecionados via checkbox."""
    if not LancamentoRecebimento:
        flash('Módulo financeiro não disponível.', 'danger')
        return redirect(url_for('financeiro.recebimento_index'))

    ids_raw = request.form.getlist('ids')
    try:
        ids = [int(i) for i in ids_raw if i.isdigit()]
    except (ValueError, AttributeError):
        ids = []

    if not ids:
        flash('Nenhum lançamento selecionado.', 'warning')
        return redirect(url_for('financeiro.recebimento_index', **_preserve_filters()))

    if LancamentoRecebimento.excluir_lote(ids):
        flash(f'{len(ids)} lançamento(s) excluído(s) com sucesso!', 'success')
    else:
        flash('Erro ao excluir lançamentos.', 'danger')

    return redirect(url_for('financeiro.recebimento_index', **_preserve_filters()))


# =======================================================================
# Contas a pagar e a receber do ESCRITÓRIO (Documento E, fase 2)
#
# A baixa manual passa por registrar_baixa() — o ÚNICO escritor de
# fin_titulo_baixas (regra de ouro do documento). Estas rotas nunca tocam
# fin_titulo_baixas nem fin_titulos.status diretamente.
# =======================================================================
import re
from datetime import date
from decimal import Decimal, InvalidOperation

from flask_login import current_user

from models.fin_titulo import FinTitulo, FinCategoria, FinProgramacao
from utils.atividade import registrar
from utils.db_helper import execute_query
from utils.financeiro_core import registrar_baixa, BaixaInvalida


def _dec_form(raw):
    """'1.234,56' ou '1234.56' → Decimal (levanta InvalidOperation)."""
    s = (str(raw or '')).strip()
    if not s:
        raise InvalidOperation('vazio')
    if ',' in s:
        s = s.replace('.', '').replace(',', '.')
    return Decimal(s)


def _filtros_titulos():
    keys = ('tipo', 'status', 'venc_de', 'venc_ate', 'categoria_id', 'busca', 'emp',
            'lista', 'aba', 'mes', 'per', 'de', 'ate')
    return {k: request.form.get(k) or request.args.get(k) or '' for k in keys}


def _empresas_ctx():
    """(empresas ativas, ids selecionados no ?emp=, mapa id->apelido).

    ``emp`` é CSV de cliente_ids; vazio = todas. Ids fora das minhas empresas
    são descartados — ninguém enxerga empresa que não está marcada.
    """
    from models.fin_empresa import FinEmpresa
    emps = FinEmpresa.listar()
    validos = {e['cliente_id'] for e in emps}
    raw = (request.args.get('emp') or request.form.get('emp') or '').strip()
    sel = [int(x) for x in raw.split(',') if x.isdigit() and int(x) in validos]
    mapa = {e['cliente_id']: e['apelido'] for e in emps}
    return emps, sel, mapa


def _ve_recebidos():
    """27/11/2026 — Anderson (acesso da Alessandra): quem não tem "ver Recebido, A receber e as contas a pagar" enxerga em
    Cobranças só Atrasados, Inadimplentes, Acordos, Perdidos e Cancelados; o admin vê tudo."""
    return current_user.is_admin() or current_user.has_permission('financeiro.titulos.recebidos')


def _sits_permitidas(f):
    """Relatório de cobranças: sem "ver Recebido / A receber", só vencidos e perdidos."""
    from utils import relatorio_titulos as RT
    if not _ve_recebidos():
        f['sit'] = (f['sit'] & set(RT.SITS_ATRASO)) or set(RT.SITS_ATRASO)
    return f


@financeiro.route('/financeiro/titulos')
@permission_required('financeiro.titulos')
def titulos():
    """Contas a pagar e a receber do escritório, em ordem de vencimento."""
    tipo = request.args.get('tipo', 'R')
    if tipo not in ('R', 'P', 'todos'):
        tipo = 'R'
    if (tipo != 'R' or request.args.get('lista')) and not _ve_recebidos():
        flash('Seu perfil vê em Cobranças só os a vencer, atrasados, inadimplentes, acordos, perdidos e cancelados.', 'warning')
        return redirect(url_for('financeiro.titulos'))
    status = request.args.get('status', 'abertos')
    venc_de = request.args.get('venc_de') or None
    venc_ate = request.args.get('venc_ate') or None
    categoria_id = request.args.get('categoria_id') or None
    busca = (request.args.get('busca') or '').strip() or None

    from models.fin_titulo import FinCentroCusto
    centro_id = request.args.get('centro') or None
    emps, sel, mapa = _empresas_ctx()
    if tipo == 'R' and not request.args.get('lista'):
        return _titulos_receber(emps, sel)
    lista = FinTitulo.listar(tipo=None if tipo == 'todos' else tipo,
                             status=status, venc_de=venc_de, venc_ate=venc_ate,
                             categoria_id=categoria_id, busca=busca,
                             empresa_ids=sel, centro_id=centro_id)
    return render_template(
        'financeiro/titulos.html',
        titulos=lista,
        resumo=FinTitulo.resumo(empresa_ids=sel),
        categorias=FinCategoria.listar(),
        centros=FinCentroCusto.listar(),
        hoje=date.today(),
        fin_empresas=emps, sel_empresas=sel, emp_mapa=mapa,
        filtros=dict(tipo=tipo, status=status, venc_de=venc_de or '',
                     venc_ate=venc_ate or '', categoria_id=categoria_id or '',
                     busca=busca or '', emp=','.join(map(str, sel)),
                     centro=centro_id or ''))


def _titulos_receber(emps, sel):
    """A receber em 3 abas: Recebido / A receber / Inadimplentes (12/11/2026).

    A lista antiga (tabela com todos os filtros) segue em ?tipo=R&lista=1 e o
    A pagar em ?tipo=P.
    """
    from models.fin_titulo import FinCentroCusto
    from utils import titulos_receber as TR
    mes = None
    raw = (request.args.get('mes') or '').strip()
    if re.match(r'^\d{4}-\d{2}$', raw):
        try:
            mes = date(int(raw[:4]), int(raw[5:]), 1)
        except ValueError:
            mes = None
    ve_rec = _ve_recebidos()
    aba = request.args.get('aba') if request.args.get('aba') in ('rec', 'abe', 'atr', 'ina', 'ac', 'perd', 'canc') else ('abe' if ve_rec else 'atr')
    # 01/12/2026 — Anderson: "libere o A vencer para a Alessandra, mas não mostre os totais a vencer". Sem a ação
    # "ver Recebido / A receber", a aba A receber aparece com os títulos, sem o valor da aba, sem os subtotais e
    # sem o total da barra de filtros; o Recebido continua escondido. ve_tot_av = mostra os totais do a vencer.
    if not ve_rec and aba == 'rec':
        aba = 'atr'
    # Período (17/11/2026): per=mes|ant|ano|datas (+ de/ate). Vale a baixa no Recebido e o vencimento nas outras.
    per_raw = request.args.get('per') if request.args.get('per') in ('mes', 'ant', 'ano', 'datas') else ''
    def _d(k):
        try:
            return date.fromisoformat((request.args.get(k) or '').strip()[:10])
        except ValueError:
            return None
    per = TR.periodo(per_raw, _d('de'), _d('ate')) if per_raw else None
    m = TR.montar(empresa_ids=sel, mes=mes, per=per)
    from utils.cobranca_grupo import ids_dos_grupos
    grupos_ids = ids_dos_grupos(m['filtros']['grupos'])      # 17/11/2026: botão "Cobrar o grupo" quando um grupo está no filtro
    emp = ','.join(map(str, sel))
    return render_template(
        'financeiro/titulos_receber.html', m=m, aba=aba, per=per_raw if per else '', grupos_ids=grupos_ids, ve_rec=ve_rec, ve_tot_av=ve_rec,
        pode_perd=current_user.has_permission('financeiro.titulos.excluir'),
        pode_acordo=current_user.has_permission('financeiro.cobranca.vincular'),   # 26/11/2026: Acordos
        brl=TR.brl, ROMPE_AC=__import__('utils.acordos', fromlist=['ROMPE']).ROMPE,
        categorias=FinCategoria.listar(), centros=FinCentroCusto.listar(),
        hoje=m['hoje'], fin_empresas=emps, sel_empresas=sel,
        filtros=dict(tipo='R', emp=emp, aba=aba, mes=raw if mes else '',
                     per=per_raw if per else '', de=(request.args.get('de') or '') if per_raw == 'datas' else '',
                     ate=(request.args.get('ate') or '') if per_raw == 'datas' else ''))


@financeiro.route('/financeiro/titulos/relatorio')
@permission_required('financeiro.titulos')
def titulos_relatorio():
    """Relatório de títulos a receber em PDF ou Excel (17/11/2026), montado na caixa "Gerar relatório".

    Anderson: "ao clicar no relatório abra uma caixa e nela escolhemos o que queremos... pode ser que eu
    precise retirar um extrato de tudo... com muitos filtros e dando a opção de combinar"; "consultas por
    Grupo, por periodo, por clientes ou avulsos... por algum serviço especifico"; "detalhado por serviços";
    "Por banco". Os filtros e o desenho estão em utils/relatorio_titulos.py."""
    import os
    from io import BytesIO
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from flask import send_file
    from utils import relatorio_titulos as RT
    f = _sits_permitidas(RT.ler_filtros(request.args))
    fatos, _ = RT.coletar(f, fresco=True)
    rot = _relatorio_rotulos(f)
    agora = datetime.now(ZoneInfo('America/Sao_Paulo'))
    logo = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'static', 'images', 'logo.png')
    titulo = (request.args.get('titulo') or '').strip()[:80] or 'Relatório de cobranças'
    ctx = {'fatos': fatos, 'f': f, 'filtros': RT.descrever(f, rot), 'titulo': titulo,
           'gerado_em': agora.strftime('%d/%m/%Y %H:%M'), 'gerado_por': getattr(current_user, 'nome', '') or '',
           'logo_path': logo if os.path.exists(logo) else None}
    xlsx = request.args.get('fmt') == 'xlsx'
    dados = RT.gerar_xlsx(ctx) if xlsx else RT.gerar_pdf(ctx)
    registrar('leitura.exportou_arquivo', 'financeiro', tabela='fin_titulos',
              depois={'relatorio': titulo, 'formato': 'xlsx' if xlsx else 'pdf', 'lancamentos': len(fatos),
                      'filtros': ' · '.join(ctx['filtros'])[:400]})
    nome = f"titulos-a-receber-{agora.strftime('%Y-%m-%d-%H%M')}." + ('xlsx' if xlsx else 'pdf')
    mime = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' if xlsx else 'application/pdf'
    return send_file(BytesIO(dados), as_attachment=xlsx or request.args.get('baixar') == '1',
                     download_name=nome, mimetype=mime)


def _relatorio_rotulos(f):
    """Nomes para escrever os filtros no cabeçalho do relatório."""
    from utils import relatorio_titulos as RT
    rot = {'grupos': {'sem': 'Sem grupo'}, 'clientes': {}, 'empresas': {}, 'bancos': dict(RT.BANCO_ESPECIAL)}
    rot['bancos'].update(RT.BANCO_NOME)
    ids = [int(x) for x in f['grupos'] if x.isdigit()]
    if ids:
        for r in execute_query(f"SELECT id, nome FROM grupos_clientes WHERE id IN ({','.join(['%s'] * len(ids))})", tuple(ids), fetch=True) or []:
            rot['grupos'][str(r['id'])] = r['nome']
    ids = [int(x) for x in f['clientes'] if x.isdigit()]
    if ids:
        for r in execute_query(f"SELECT id, numero_cliente, nome_razao_social FROM clientes WHERE id IN ({','.join(['%s'] * len(ids))})", tuple(ids), fetch=True) or []:
            rot['clientes'][str(r['id'])] = ((str(r['numero_cliente']) + ' · ') if r['numero_cliente'] else '') + (r['nome_razao_social'] or '')
    for r in execute_query("SELECT cliente_id, apelido FROM fin_empresas", fetch=True) or []:
        rot['empresas'][str(r['cliente_id'])] = r['apelido']
    for k in list(f['bancos']):
        if k.startswith('x:'):
            rot['bancos'][k] = k[2:].upper()
    return rot


@financeiro.route('/financeiro/titulos/relatorio/previa')
@permission_required('financeiro.titulos')
def titulos_relatorio_previa():
    """Quantos lançamentos e quanto dá, ao vivo, e as opções de cada filtro (só o que existe com os outros
    marcados) — a caixa pede a cada clique."""
    from utils import relatorio_titulos as RT
    return jsonify(RT.previa(_sits_permitidas(RT.ler_filtros(request.args)), sits=None if _ve_recebidos() else RT.SITS_ATRASO))


@financeiro.route('/financeiro/titulos/novo', methods=['POST'])
@permission_required('financeiro.titulos')
def titulo_novo():
    f = request.form
    tipo = f.get('tipo')
    contraparte = (f.get('contraparte_nome') or '').strip()
    categoria_id = (f.get('categoria_id') or '').strip()
    descricao = (f.get('descricao') or '').strip()
    competencia = (f.get('competencia') or '').strip()      # YYYY-MM
    vencimento = (f.get('vencimento') or '').strip()
    emissao = (f.get('emissao') or '').strip() or date.today().isoformat()

    from models.fin_empresa import FinEmpresa
    empresa_raw = (f.get('empresa_id') or '').strip()

    valor = None
    erro = None
    if not empresa_raw.isdigit() or int(empresa_raw) not in FinEmpresa.ids_validos():
        erro = 'Escolha a empresa do lançamento.'
    elif tipo not in ('R', 'P'):
        erro = 'Escolha o tipo: a receber ou a pagar.'
    elif not contraparte:
        erro = 'Informe de quem é o título (contraparte).'
    elif not descricao:
        erro = 'Informe a descrição.'
    elif not categoria_id.isdigit():
        erro = 'Escolha a categoria.'
    elif not re.match(r'^\d{4}-\d{2}$', competencia):
        erro = 'Informe a competência (mês de referência).'
    elif not vencimento:
        erro = 'Informe o vencimento.'
    else:
        try:
            valor = _dec_form(f.get('valor'))
            if valor <= 0:
                erro = 'Valor deve ser maior que zero.'
        except InvalidOperation:
            erro = 'Valor inválido.'
    if erro:
        flash(erro, 'danger')
        return redirect(url_for('financeiro.titulos', **_filtros_titulos()))

    centro_raw = (f.get('centro_custo_id') or '').strip()
    tid = FinTitulo.criar(
        empresa_id=int(empresa_raw),
        centro_custo_id=int(centro_raw) if centro_raw.isdigit() else None,
        tipo=tipo, contraparte_nome=contraparte,
        contraparte_doc=(f.get('contraparte_doc') or '').strip() or None,
        categoria_id=int(categoria_id), descricao=descricao,
        competencia=competencia + '-01', emissao=emissao,
        vencimento=vencimento, valor=valor,
        observacao=(f.get('observacao') or '').strip() or None)
    # "Repetir todo mês": cria a PROGRAMAÇÃO junto e amarra o título deste mês
    # nela (com a chave_idem da competência — a geração automática do mês não
    # vai duplicar o que já foi lançado à mão).
    if tid and f.get('repetir_mensal') == 'on':
        from models.fin_titulo import FinProgramacao
        pid = FinProgramacao.criar(
            empresa_id=int(empresa_raw), tipo=tipo, descricao=descricao,
            contraparte_nome=contraparte,
            contraparte_doc=(f.get('contraparte_doc') or '').strip() or None,
            categoria_id=int(categoria_id),
            centro_custo_id=int(centro_raw) if centro_raw.isdigit() else None,
            valor_esperado=valor,
            dia_vencimento=int(vencimento[8:10]),
            variavel=f.get('natureza') == 'variavel',
            inicio=competencia + '-01')
        if pid:
            execute_query(
                'UPDATE fin_titulos SET programacao_id = %s, chave_idem = %s '
                'WHERE id = %s',
                (pid, f'prog:{pid}:comp:{competencia}', tid))
            registrar('escrita.criou_programacao', 'financeiro',
                      tabela='fin_programacoes', registro_id=pid,
                      depois={'descricao': descricao, 'valor': str(valor),
                              'dia': int(vencimento[8:10]),
                              'variavel': f.get('natureza') == 'variavel',
                              'origem': 'novo_titulo'})
            flash(f'Programação mensal criada — todo mês nasce um título de '
                  f'"{descricao}".', 'success')

    if tid:
        registrar('escrita.criou_titulo', 'financeiro', tabela='fin_titulos',
                  registro_id=tid,
                  depois={'empresa_id': int(empresa_raw), 'tipo': tipo,
                          'contraparte': contraparte,
                          'descricao': descricao, 'valor': str(valor),
                          'competencia': competencia, 'vencimento': vencimento})
        flash('Título lançado!', 'success')
    else:
        flash('Erro ao lançar o título.', 'danger')
    return redirect(url_for('financeiro.titulos', **_filtros_titulos()))


@financeiro.route('/financeiro/titulos/<int:titulo_id>/baixar', methods=['POST'])
@permission_required('financeiro.titulos')
def titulo_baixar(titulo_id):
    f = request.form
    try:
        valor = _dec_form(f.get('valor'))
        extras = {}
        for campo in ('juros', 'multa', 'desconto'):
            extras[campo] = _dec_form(f.get(campo)) if (f.get(campo) or '').strip() else 0
    except InvalidOperation:
        flash('Valor inválido na baixa.', 'danger')
        return redirect(url_for('financeiro.titulos', **_filtros_titulos()))

    # A pergunta das três opções (E2.3): 'juros' e 'desconto' já chegam com os
    # campos divididos pelo JS; 'reajuste' atualiza a mensalidade da programação
    # daqui pra frente — e o título deste mês, para a baixa fechar exata.
    decisao = (f.get('decisao') or '').strip()
    if decisao == 'reajuste':
        from models.fin_titulo import FinProgramacao
        t = FinTitulo.get_by_id(titulo_id)
        if t and t.get('programacao_id') and t['status'] == 'aberto' \
                and not t['valor_baixado']:
            antigo = FinProgramacao.reajustar(t['programacao_id'], valor)
            if antigo is not None:
                execute_query('UPDATE fin_titulos SET valor = %s '
                              "WHERE id = %s AND status = 'aberto'",
                              (valor, titulo_id))
                registrar('escrita.reajustou_programacao', 'financeiro',
                          tabela='fin_programacoes',
                          registro_id=t['programacao_id'],
                          antes={'valor_esperado': str(antigo)},
                          depois={'valor_esperado': str(valor),
                                  'titulo_id': titulo_id})
                flash(f'Mensalidade reajustada: '
                      f'R$ {float(antigo):.2f} → R$ {float(valor):.2f} '
                      'daqui pra frente.', 'success')

    try:
        r = registrar_baixa(
            titulo_id, valor, f.get('data_baixa') or date.today().isoformat(),
            'manual', referencia=(f.get('referencia') or '').strip() or None,
            usuario_id=current_user.id, **extras)
    except BaixaInvalida as e:
        flash(str(e), 'danger')
        return redirect(url_for('financeiro.titulos', **_filtros_titulos()))

    if not r['criada']:
        flash('Essa baixa já estava registrada — nada foi duplicado.', 'warning')
    else:
        registrar('escrita.baixou_titulo', 'financeiro',
                  tabela='fin_titulo_baixas', registro_id=r['baixa_id'],
                  depois={'titulo_id': titulo_id, 'valor': str(valor),
                          'status_resultante': r['status'], **{
                              k: str(v) for k, v in extras.items() if v}})
        if r['status'] == 'liquidado':
            from utils.pagamento_agradecimento import depois_da_baixa_manual
            flash('Baixa registrada — título liquidado!'
                  + depois_da_baixa_manual(titulo_id, f.get('agradecer') == '1', current_user.id), 'success')
        else:
            flash('Baixa parcial registrada — título segue em aberto pelo saldo.',
                  'success')
    return redirect(url_for('financeiro.titulos', **_filtros_titulos()))


@financeiro.route('/financeiro/titulos/<int:titulo_id>/cancelar', methods=['POST'])
@permission_required('financeiro.titulos')
def titulo_cancelar(titulo_id):
    t = FinTitulo.get_by_id(titulo_id)
    if not t:
        flash('Título não encontrado.', 'danger')
        return redirect(url_for('financeiro.titulos', **_filtros_titulos()))
    if t['status'] == 'cancelado':
        flash('Este título já estava cancelado.', 'warning')
        return redirect(url_for('financeiro.titulos', **_filtros_titulos()))
    if FinTitulo.cancelar(titulo_id):
        registrar('escrita.cancelou_titulo', 'financeiro', tabela='fin_titulos',
                  registro_id=titulo_id,
                  antes={'status': t.get('status') if t else None},
                  depois={'status': 'cancelado',
                          'descricao': t.get('descricao') if t else None})
        flash('Título cancelado.', 'success')
    else:
        flash('Não deu para cancelar: título já tem baixa (ou já está '
              'liquidado/cancelado).', 'warning')
    return redirect(url_for('financeiro.titulos', **_filtros_titulos()))


@financeiro.route('/financeiro/titulos/<int:titulo_id>/perdido', methods=['POST'])
@permission_required('financeiro.titulos')
def titulo_perdido(titulo_id):
    """Marca como PERDIDO (não vai pagar): cancela guardando motivo, quem e quando.
    Só título a receber sem nenhuma baixa — o que já tem pagamento parcial se resolve na baixa."""
    motivo = (request.form.get('motivo') or '').strip()[:200]
    t = FinTitulo.get_by_id(titulo_id)
    if not t or t['tipo'] != 'R':
        flash('Título não encontrado.', 'danger')
    elif not motivo:
        flash('Escreva o motivo (ex.: cliente fechou, perdoado, não vai pagar).', 'warning')
    elif not FinTitulo.cancelar(titulo_id):
        flash('Não deu para marcar como perdido: o título já tem pagamento ou não está em aberto.', 'warning')
    else:
        execute_query('UPDATE fin_titulos SET perdido_em = NOW(), perdido_por = %s, perdido_motivo = %s '
                      'WHERE id = %s', (current_user.id, motivo, titulo_id))
        registrar('escrita.marcou_titulo_perdido', 'financeiro', tabela='fin_titulos', registro_id=titulo_id,
                  antes={'status': t['status']},
                  depois={'status': 'perdido', 'motivo': motivo, 'cliente_id': t.get('cliente_id'),
                          'valor': str(t['valor']), 'vencimento': str(t['vencimento'])})
        flash('Título marcado como perdido — fica guardado na aba Perdidos.', 'success')
    return redirect(url_for('financeiro.titulos', **_filtros_titulos()))


@financeiro.route('/financeiro/titulos/<int:titulo_id>/perdido/voltar', methods=['POST'])
@permission_required('financeiro.titulos')
def titulo_perdido_voltar(titulo_id):
    """Desfaz o perdido: o título volta para em aberto."""
    t = FinTitulo.get_by_id(titulo_id)
    if not t or t['status'] != 'cancelado' or not t.get('perdido_em'):
        flash('Este título não está nos perdidos.', 'warning')
    else:
        execute_query("UPDATE fin_titulos SET status = 'aberto', perdido_em = NULL, perdido_por = NULL, "
                      "perdido_motivo = NULL WHERE id = %s AND status = 'cancelado' AND valor_baixado = 0",
                      (titulo_id,))
        registrar('escrita.voltou_titulo_perdido', 'financeiro', tabela='fin_titulos', registro_id=titulo_id,
                  antes={'status': 'perdido', 'motivo': t.get('perdido_motivo')}, depois={'status': 'aberto'})
        flash('Título voltou para em aberto.', 'success')
    return redirect(url_for('financeiro.titulos', **_filtros_titulos()))


@financeiro.route('/financeiro/titulos/<int:titulo_id>/excluir', methods=['POST'])
@permission_required('financeiro.titulos')
def titulo_excluir(titulo_id):
    t = FinTitulo.get_by_id(titulo_id)
    if not t:
        flash('Título não encontrado.', 'danger')
        return redirect(url_for('financeiro.titulos', **_filtros_titulos()))
    if FinTitulo.excluir(titulo_id):
        registrar('escrita.excluiu_titulo', 'financeiro', tabela='fin_titulos',
                  registro_id=titulo_id,
                  antes={'descricao': t.get('descricao') if t else None,
                         'valor': str(t.get('valor')) if t else None})
        flash('Título excluído.', 'success')
    else:
        flash('Não deu para excluir: só título aberto, sem baixa e lançado à '
              'mão pode ser excluído — os demais se cancelam.', 'warning')
    return redirect(url_for('financeiro.titulos', **_filtros_titulos()))


# =======================================================================
# Categorias do plano gerencial (Documento E, fase 3)
# =======================================================================
@financeiro.route('/financeiro/categorias')
@permission_required('financeiro.categorias')
def categorias():
    from models.fin_titulo import FinCentroCusto
    # Por padrão a tela mostra só o que está EM USO. As desativadas continuam
    # alcançáveis por ?ver=todas — sem isso não haveria como reativar —, mas
    # não poluem a leitura: depois da migração do plano elas eram 40 e
    # apareciam no meio das vivas, cinzas, dando a impressão de sujeira.
    ver_todas = request.args.get('ver') == 'todas'
    cats = FinCategoria.listar(apenas_ativas=False)
    return render_template('financeiro/categorias.html',
                           categorias=cats,
                           ver_todas=ver_todas,
                           qtd_inativas=sum(1 for c in cats if not c['ativo']),
                           total_ativas=sum(1 for c in cats if c['ativo']),
                           blocos=FinCategoria.blocos(apenas_ativas=not ver_todas),
                           grupos=FinCategoria.grupos(),
                           pais=FinCategoria.pais(),
                           centros=FinCentroCusto.listar(apenas_ativos=False),
                           usos_centros=FinCentroCusto.usos(),
                           usos=FinCategoria.usos())


@financeiro.route('/financeiro/categorias/nova', methods=['POST'])
@permission_required('financeiro.categorias')
def categoria_nova():
    tipo = request.form.get('tipo')
    grupo = (request.form.get('grupo_novo') or '').strip() \
        or (request.form.get('grupo') or '').strip()
    nome = (request.form.get('nome') or '').strip()
    pai_raw = (request.form.get('pai_id') or '').strip()
    if pai_raw.isdigit():
        # SUBcategoria: herda tipo, grupo e ordem do pai — só o nome importa.
        if not nome:
            flash('Informe o nome da subcategoria.', 'danger')
        elif FinCategoria.criar(None, None, nome, pai_id=int(pai_raw)):
            registrar('escrita.criou_categoria_fin', 'financeiro',
                      tabela='fin_categorias',
                      depois={'pai_id': int(pai_raw), 'nome': nome, 'sub': True})
            flash(f'Subcategoria "{nome}" criada.', 'success')
        else:
            flash('Não deu: pai inválido (sub de sub não existe) ou nome '
                  'repetido no grupo.', 'warning')
        return redirect(url_for('financeiro.categorias'))
    # Os quatro tipos, nao dois. O modal sempre ofereceu Investimento e
    # Transferencia, e esta linha recusava os dois calada: a pessoa escolhia,
    # clicava em Criar e recebia "preencha tipo, grupo e nome" com tudo
    # preenchido. So a migracao criava categoria desses tipos.
    if tipo not in FinCategoria.TIPOS or not grupo or not nome:
        flash('Preencha tipo, grupo e nome da categoria.', 'danger')
    elif FinCategoria.criar(tipo, grupo, nome):
        registrar('escrita.criou_categoria_fin', 'financeiro',
                  tabela='fin_categorias',
                  depois={'tipo': tipo, 'grupo': grupo, 'nome': nome})
        flash(f'Categoria "{nome}" criada no grupo {grupo}.', 'success')
    else:
        flash('Essa categoria já existe nesse grupo.', 'warning')
    return redirect(url_for('financeiro.categorias'))


@financeiro.route('/financeiro/categorias/nova-inline', methods=['POST'])
@permission_required('financeiro.categorias')
def categoria_nova_inline():
    """Cria categoria/subcategoria DE DENTRO do assistente e devolve JSON.

    Por que existe: classificar um lançamento e descobrir que a categoria não
    existe obrigava a sair da tela, ir em CATEGORIAS, criar, voltar e recomeçar
    o assistente do passo 1 — perdendo o que já tinha sido escolhido. Quem
    classifica extrato faz isso dezenas de vezes seguidas.

    Mesma regra de ``categoria_nova``: mesmo modelo, mesma trava de duplicata,
    mesma auditoria. O que muda é só a resposta — JSON em vez de redirect —
    porque quem chama é o assistente e ele precisa do ID para já usar.

    ``nivel``:
      'grupo'     -> grupo novo + primeira categoria dele (precisa tipo+grupo+nome)
      'categoria' -> categoria num grupo que já existe (precisa tipo+grupo+nome)
      'sub'       -> subcategoria de uma mãe (precisa pai_id+nome)
    """
    nivel = (request.form.get('nivel') or '').strip()
    nome = (request.form.get('nome') or '').strip()
    if not nome:
        return jsonify({'ok': False, 'erro': 'Informe o nome.'}), 400
    if len(nome) > 120:
        return jsonify({'ok': False, 'erro': 'Nome longo demais.'}), 400

    if nivel == 'sub':
        pai_raw = (request.form.get('pai_id') or '').strip()
        if not pai_raw.isdigit():
            return jsonify({'ok': False, 'erro': 'Categoria mãe inválida.'}), 400
        novo_id = FinCategoria.criar(None, None, nome, pai_id=int(pai_raw))
        if not novo_id:
            return jsonify({'ok': False, 'erro': 'Já existe uma com esse nome aqui '
                                                 '(ou a mãe já é subcategoria).'}), 409
        registrar('escrita.criou_categoria_fin', 'financeiro', tabela='fin_categorias',
                  registro_id=novo_id,
                  depois={'pai_id': int(pai_raw), 'nome': nome, 'sub': True,
                          'origem': 'assistente do extrato'})
    else:
        tipo = (request.form.get('tipo') or '').strip()
        grupo = (request.form.get('grupo') or '').strip()
        if tipo not in FinCategoria.TIPOS or not grupo:
            return jsonify({'ok': False, 'erro': 'Tipo ou grupo inválido.'}), 400
        novo_id = FinCategoria.criar(tipo, grupo, nome)
        if not novo_id:
            return jsonify({'ok': False, 'erro': f'"{nome}" já existe nesse grupo.'}), 409
        registrar('escrita.criou_categoria_fin', 'financeiro', tabela='fin_categorias',
                  registro_id=novo_id,
                  depois={'tipo': tipo, 'grupo': grupo, 'nome': nome,
                          'origem': 'assistente do extrato'})

    # Lê do banco o que foi gravado em vez de devolver o que veio no formulário:
    # a SUBcategoria herda tipo e grupo da mãe, e é com esses valores que o
    # assistente monta a <option> nova. Devolver o do formulário faria a opção
    # nascer num grupo que não é o dela e sumir do cartão.
    nova = execute_query(
        'SELECT id, tipo, grupo, nome, pai_id FROM fin_categorias WHERE id = %s',
        (novo_id,), fetch=True, fetch_one=True) or {}
    return jsonify({'ok': True, 'id': novo_id, 'nome': nova.get('nome') or nome,
                    'grupo': nova.get('grupo') or '', 'tipo': nova.get('tipo') or '',
                    'pai_id': nova.get('pai_id') or ''})


@financeiro.route('/financeiro/categorias/<int:cat_id>/renomear', methods=['POST'])
@permission_required('financeiro.categorias')
def categoria_renomear(cat_id):
    nome = (request.form.get('nome') or '').strip()
    if not nome:
        flash('Informe o novo nome.', 'danger')
    elif FinCategoria.renomear(cat_id, nome):
        registrar('escrita.renomeou_categoria_fin', 'financeiro',
                  tabela='fin_categorias', registro_id=cat_id,
                  depois={'nome': nome})
        flash('Categoria renomeada.', 'success')
    else:
        flash('Não consegui renomear (nome repetido no grupo?).', 'warning')
    return redirect(url_for('financeiro.categorias'))


@financeiro.route('/financeiro/categorias/<int:cat_id>/editar', methods=['POST'])
@permission_required('financeiro.categorias')
def categoria_editar(cat_id):
    """Nome, grupo e pai numa tacada — o renomear so mexia no nome."""
    nome = (request.form.get('nome') or '').strip()
    grupo = (request.form.get('grupo_novo') or '').strip() \
        or (request.form.get('grupo') or '').strip()
    pai_raw = (request.form.get('pai_id') or '').strip()
    pai_id = int(pai_raw) if pai_raw.isdigit() else None

    if not nome:
        flash('Informe o nome.', 'danger')
        return redirect(url_for('financeiro.categorias'))

    antes = next((c for c in FinCategoria.listar(apenas_ativas=False)
                  if c['id'] == cat_id), None)
    ok, motivo = FinCategoria.editar(cat_id, nome, grupo, pai_id)
    if ok:
        registrar('escrita.editou_categoria_fin', 'financeiro',
                  tabela='fin_categorias', registro_id=cat_id,
                  antes={'nome': (antes or {}).get('nome'),
                         'grupo': (antes or {}).get('grupo'),
                         'pai_id': (antes or {}).get('pai_id')},
                  depois={'nome': nome, 'grupo': grupo, 'pai_id': pai_id})
        flash(f'"{nome}" atualizada.', 'success')
    else:
        flash(motivo, 'warning')
    return redirect(url_for('financeiro.categorias'))


@financeiro.route('/financeiro/categorias/<int:cat_id>/alternar', methods=['POST'])
@permission_required('financeiro.categorias')
def categoria_alternar(cat_id):
    atual = next((c for c in FinCategoria.listar(apenas_ativas=False)
                  if c['id'] == cat_id), None)
    if not atual:
        flash('Categoria não encontrada.', 'danger')
    else:
        FinCategoria.set_ativa(cat_id, not atual['ativo'])
        registrar('escrita.alternou_categoria_fin', 'financeiro',
                  tabela='fin_categorias', registro_id=cat_id,
                  antes={'ativo': bool(atual['ativo'])},
                  depois={'ativo': not atual['ativo']})
        flash(('Categoria reativada.' if not atual['ativo']
               else 'Categoria desativada — some dos lançamentos novos; '
                    'os títulos antigos continuam com ela.'), 'success')
    return redirect(url_for('financeiro.categorias'))


# =======================================================================
# Centros de custo (E2.2) — GO, SP e GERAL (rateia meio a meio na leitura)
# =======================================================================
@financeiro.route('/financeiro/centros/novo', methods=['POST'])
@permission_required('financeiro.categorias')
def centro_novo():
    from models.fin_titulo import FinCentroCusto
    nome = (request.form.get('nome') or '').strip().upper()
    rateia = request.form.get('rateia') == 'on'
    if not nome:
        flash('Informe o nome do centro de custo.', 'danger')
    elif FinCentroCusto.criar(nome, rateia):
        registrar('escrita.criou_centro_custo', 'financeiro',
                  tabela='fin_centros_custo',
                  depois={'nome': nome, 'rateia': rateia})
        flash(f'Centro de custo "{nome}" criado.', 'success')
    else:
        flash('Esse centro de custo já existe.', 'warning')
    return redirect(url_for('financeiro.categorias'))


@financeiro.route('/financeiro/centros/<int:cc_id>/editar', methods=['POST'])
@permission_required('financeiro.categorias')
def centro_editar(cc_id):
    """Nome e rateio — o renomear só mexia no nome, e o rateio é o que
    muda o número do relatório."""
    from models.fin_titulo import FinCentroCusto
    nome = (request.form.get('nome') or '').strip().upper()
    rateia = request.form.get('rateia') == 'on'
    if not nome:
        flash('Informe o nome do centro de custo.', 'danger')
        return redirect(url_for('financeiro.categorias'))

    antes = next((x for x in FinCentroCusto.listar(apenas_ativos=False)
                  if x['id'] == cc_id), None)
    ok, motivo = FinCentroCusto.editar(cc_id, nome, rateia)
    if ok:
        registrar('escrita.editou_centro_custo', 'financeiro',
                  tabela='fin_centros_custo', registro_id=cc_id,
                  antes={'nome': (antes or {}).get('nome'),
                         'rateia': (antes or {}).get('rateia')},
                  depois={'nome': nome, 'rateia': rateia})
        flash(f'Centro de custo "{nome}" atualizado.', 'success')
    else:
        flash(motivo, 'warning')
    return redirect(url_for('financeiro.categorias'))


@financeiro.route('/financeiro/centros/<int:cc_id>/alternar', methods=['POST'])
@permission_required('financeiro.categorias')
def centro_alternar(cc_id):
    from models.fin_titulo import FinCentroCusto
    atual = next((x for x in FinCentroCusto.listar(apenas_ativos=False)
                  if x['id'] == cc_id), None)
    if not atual:
        flash('Centro de custo não encontrado.', 'danger')
    else:
        FinCentroCusto.set_ativo(cc_id, not atual['ativo'])
        registrar('escrita.alternou_centro_custo', 'financeiro',
                  tabela='fin_centros_custo', registro_id=cc_id,
                  depois={'ativo': not atual['ativo']})
        flash('Centro de custo atualizado.', 'success')
    return redirect(url_for('financeiro.categorias'))


# =======================================================================
# DRE gerencial (Documento E, seção 7)
# =======================================================================
_DRE_IMPOSTOS = 'Impostos sobre serviço'
_DRE_FINANCEIRAS = 'Financeiras'
_DRE_MESES = ['Jan', 'Fev', 'Mar', 'Abr', 'Mai', 'Jun',
              'Jul', 'Ago', 'Set', 'Out', 'Nov', 'Dez']


def _aplicar_centro(rows, centro_sel, centros):
    """Peneira do centro de custo COM o rateio (E2.2).

    centro_sel None → devolve tudo (visão TODOS). Centro normal (GO/SP) →
    linhas dele + fração IGUAL das linhas dos centros que rateiam (GERAL
    com GO e SP = meio a meio). Centro que rateia (GERAL) → só as linhas
    cruas dele, sem rateio (a tela avisa). Linhas SEM centro ficam de fora
    das visões filtradas — a nota diz quanto ficou de fora, para o buraco
    aparecer em vez de sumir.
    """
    if not centro_sel:
        return rows, None
    ativos = [c for c in centros if c['ativo']]
    base = [c for c in ativos if not c['rateia']]
    rateiam = {c['id'] for c in ativos if c['rateia']}
    alvo_rateia = centro_sel in rateiam
    n = len(base) or 1
    out = []
    fora_sem = Decimal('0')
    for r in rows:
        cid = r.get('centro')
        v = Decimal(str(r['total'] or 0))
        if cid == centro_sel:
            out.append(r)
        elif cid is None:
            fora_sem += abs(v)
        elif (not alvo_rateia) and cid in rateiam:
            r2 = dict(r)
            r2['total'] = v / n
            out.append(r2)
    nota = {'sem_centro': fora_sem, 'rateio': not alvo_rateia and bool(rateiam),
            'partes': n, 'cru': alvo_rateia}
    return out, nota


def _arvore_cats(cats):
    """Categoria com subcategorias vira UMA linha com o total e as subs embaixo (19/11/2026 — Anderson: "no DRE
    Gabriel total / Salário / Ajuda de custo / Comissões"). A consulta devolve a sub como "Pai · Sub"; o que foi
    lançado direto no pai, quando ele tem subs, aparece como "sem detalhar" para a soma bater."""
    arv = {}
    for c in cats:
        pai, _, sub = c['nome'].partition(' · ')
        n = arv.setdefault(pai, {'nome': pai, 'meses': [Decimal('0')] * 12, 'total': Decimal('0'),
                                 'subs': [], 'ordem': c.get('ordem') or 0})
        for i in range(12):
            n['meses'][i] += c['meses'][i]
        n['total'] += c['total']
        n['ordem'] = min(n['ordem'], c.get('ordem') or 0)
        if sub:
            n['subs'].append(dict(c, nome=sub))
        else:
            n['proprio'] = c
    for n in arv.values():
        n['subs'].sort(key=lambda s: (s.get('ordem') or 0, s['nome']))
        if n['subs'] and n.get('proprio'):
            n['subs'].insert(0, dict(n['proprio'], nome='sem detalhar'))
    return sorted(arv.values(), key=lambda n: n['nome'])


def _montar_dre(rows, grupos_vis=None):
    """Linhas de exibição do DRE na ordem da seção 7 do documento.

    Grupos R somam na RECEITA BRUTA; o grupo 'Impostos sobre serviço' desce
    antes da RECEITA LÍQUIDA; qualquer outro grupo P — **inclusive Financeiras**
    — entra no bloco operacional, na ordem do plano.

    Financeiras subiu para dentro do operacional em 02/09/2026, a pedido do
    Anderson: juros e tarifa de banco sao custo de operar, e mante-las embaixo
    fazia RESULTADO OPERACIONAL e RESULTADO LIQUIDO diferirem por trocados
    (R$ 152,28 no ano) — duas linhas quase iguais que so davam ruido.

    INVESTIMENTO (tipo I) ganhou bloco proprio, ABAIXO do resultado e FORA
    dele: comprar um apartamento nao e despesa e nao pode reduzir o lucro —
    mas some-lo da tela escondia R$ 61 mil que sairam do banco. A ultima linha,
    RESULTADO APOS INVESTIMENTOS, responde a pergunta do dono: sobrou quanto
    depois de tudo, inclusive do que eu investi.

    ``grupos_vis`` e o RECORTE: None mostra o DRE inteiro; um conjunto de nomes
    de grupo mostra so eles e devolve UM subtotal, dito com todas as letras.
    O recorte e feito aqui, no servidor, e nunca somado na tela — a mesma lei
    da previa das regras: um numero, um lugar que o calcula.
    """
    grupos = {}
    for r in rows:
        g = grupos.setdefault((r['tipo'], r['grupo']), {
            'tipo': r['tipo'], 'grupo': r['grupo'], 'ordem': r['ordem'],
            'meses': [Decimal('0')] * 12, 'total': Decimal('0'), 'cats': {}})
        g['ordem'] = min(g['ordem'], r['ordem'])
        c = g['cats'].setdefault(r['nome'], {'nome': r['nome'],
                                             'meses': [Decimal('0')] * 12,
                                             'total': Decimal('0'), 'ordem': r['ordem']})
        v = Decimal(str(r['total'] or 0))
        i = int(r['mes']) - 1
        g['meses'][i] += v
        g['total'] += v
        c['meses'][i] += v
        c['total'] += v
    for g in grupos.values():
        g['cats'] = _arvore_cats(g['cats'].values())

    def soma(lista):
        out = [Decimal('0')] * 12
        for g in lista:
            for i in range(12):
                out[i] += g['meses'][i]
        return out

    # ---- RECORTE: so os grupos escolhidos, com um subtotal proprio -------
    if grupos_vis is not None:
        vistos = sorted((g for g in grupos.values() if g['grupo'] in grupos_vis),
                        key=lambda g: (g['tipo'] != 'R', g['ordem']))
        linhas = [{'tipo': 'grupo', 'sinal': '+' if g['tipo'] == 'R' else '-',
                   'g': g} for g in vistos]
        tot = [Decimal('0')] * 12
        for g in vistos:
            for i in range(12):
                tot[i] += g['meses'][i] if g['tipo'] == 'R' else -g['meses'][i]
        linhas.append({'tipo': 'subtotal', 'recorte': True,
                       'rotulo': 'SOMA DOS %d GRUPOS MOSTRADOS' % len(vistos),
                       'meses': tot})
        return linhas

    receitas = sorted((g for (t, _n), g in grupos.items() if t == 'R'),
                      key=lambda g: g['ordem'])
    impostos = [g for (t, n), g in grupos.items()
                if t == 'P' and n == _DRE_IMPOSTOS]
    # Financeiras NAO sai mais daqui: e despesa operacional como as outras.
    operacionais = sorted((g for (t, n), g in grupos.items()
                           if t == 'P' and n != _DRE_IMPOSTOS),
                          key=lambda g: g['ordem'])
    investimentos = sorted((g for (t, _n), g in grupos.items() if t == 'I'),
                           key=lambda g: g['ordem'])

    rb = soma(receitas)
    imp = soma(impostos)
    rl = [rb[i] - imp[i] for i in range(12)]
    op = soma(operacionais)
    ro = [rl[i] - op[i] for i in range(12)]
    inv = soma(investimentos)
    apos = [ro[i] - inv[i] for i in range(12)]

    linhas = []
    for g in receitas:
        linhas.append({'tipo': 'grupo', 'sinal': '+', 'g': g})
    linhas.append({'tipo': 'subtotal', 'rotulo': 'RECEITA BRUTA', 'meses': rb})
    for g in impostos:
        linhas.append({'tipo': 'grupo', 'sinal': '-', 'g': g})
    linhas.append({'tipo': 'subtotal', 'rotulo': 'RECEITA LÍQUIDA', 'meses': rl})
    for g in operacionais:
        linhas.append({'tipo': 'grupo', 'sinal': '-', 'g': g})
    linhas.append({'tipo': 'subtotal', 'rotulo': 'RESULTADO OPERACIONAL', 'meses': ro})
    # O bloco de investimento so aparece quando existe: linha zerada num ano
    # sem investimento seria enfeite, e enfeite em relatorio vira duvida.
    if investimentos:
        for g in investimentos:
            linhas.append({'tipo': 'grupo', 'sinal': '-', 'g': g})
        linhas.append({'tipo': 'subtotal',
                       'rotulo': 'RESULTADO APÓS INVESTIMENTOS', 'meses': apos})
    return linhas


@financeiro.route('/financeiro/dre')
@permission_required('financeiro.dre')
def dre():
    """DRE gerencial do escritório — competência OU caixa, sempre rotulado."""
    from models.fin_titulo import FinDre
    # 20/11/2026 (Anderson): "a regra é entrou, aparece" — a tela abre no CAIXA; competência é a segunda opção.
    regime = request.args.get('regime', 'caixa')
    if regime not in ('competencia', 'caixa'):
        regime = 'caixa'
    ano_atual = date.today().year
    anos = FinDre.anos_com_dado()
    if ano_atual not in anos:
        anos.insert(0, ano_atual)
    try:
        ano = int(request.args.get('ano') or ano_atual)
    except ValueError:
        ano = ano_atual
    from models.fin_titulo import FinCentroCusto
    emps, sel, mapa = _empresas_ctx()
    centros = FinCentroCusto.listar()
    centro_raw = (request.args.get('centro') or '').strip()
    centro_sel = int(centro_raw) if centro_raw.isdigit() and \
        any(c['id'] == int(centro_raw) for c in centros) else None
    # Entre empresas do grupo: 'incluir' (padrao) ou 'eliminar' as duas pontas
    # dos pares aprovados entre empresas do recorte (pro-labore, aportes...).
    entre = (request.args.get('entre') or 'incluir').strip()
    if entre not in ('incluir', 'eliminar'):
        entre = 'incluir'
    rows, nota_centro = _aplicar_centro(
        FinDre.por_ano(ano, regime, empresa_ids=sel, entre_grupo=entre), centro_sel, centros)

    # Os grupos que EXISTEM no ano, na ordem do plano — é o que vira chip.
    # Sai da mesma consulta que monta a tela: um grupo sem movimento no ano
    # nao vira filtro, porque filtrar por ele daria uma tela vazia.
    ordem_g = {}
    for r in rows:
        k = (r['tipo'], r['grupo'])
        ordem_g[k] = min(ordem_g.get(k, r['ordem']), r['ordem'])
    grupos_todos = [g for (_t, g) in sorted(ordem_g, key=lambda k: (k[0] != 'R',
                                                                    ordem_g[k]))]
    bruto = (request.args.get('grupos') or '').strip()
    escolhidos = [g for g in bruto.split('|') if g in grupos_todos] if bruto else []
    # Escolher TODOS e o mesmo que nao filtrar: sem recorte, sem aviso.
    grupos_sel = escolhidos if escolhidos and len(escolhidos) < len(grupos_todos) else []
    linhas = _montar_dre(rows, set(grupos_sel) or None)
    # No celular abre um mes por vez: comeca no ULTIMO mes com movimento
    # (o retrato mais recente); sem movimento nenhum, no mes de hoje.
    mes_ini = max((i + 1 for l in linhas if l['tipo'] == 'grupo'
                   for i, v in enumerate(l['g']['meses']) if v), default=None)
    if mes_ini is None:
        mes_ini = date.today().month if ano == ano_atual else 12
    # 19/11/2026 — DRE repaginado: os números do topo e o gráfico saem das MESMAS linhas da tabela (sem recálculo na
    # tela). Com recorte de grupos não há receita x despesa do escritório, então o topo some.
    kpi = None
    if not grupos_sel:
        sub = {l['rotulo']: l['meses'] for l in linhas if l['tipo'] == 'subtotal'}
        rb = sub.get('RECEITA BRUTA', [Decimal('0')] * 12)
        ro = sub.get('RESULTADO OPERACIONAL', [Decimal('0')] * 12)
        desp = [rb[i] - ro[i] for i in range(12)]
        ativos = [i for i in range(12) if rb[i] or desp[i]]
        trb, tdesp, tro = sum(rb), sum(desp), sum(ro)
        topo = max([float(x) for x in rb + desp] or [0]) or 1.0
        meses_g = [{'mes': _DRE_MESES[i], 'rec': float(rb[i]), 'desp': float(desp[i]), 'res': float(ro[i]),
                    'h_rec': round(float(rb[i]) / topo * 100, 1), 'h_desp': round(float(desp[i]) / topo * 100, 1),
                    'tem': i in ativos} for i in range(12)]
        com_mov = [m for m in meses_g if m['tem']]
        kpi = {'rec': trb, 'desp': tdesp, 'res': tro, 'n': len(ativos),
               'margem': (float(tro) / float(trb) * 100) if trb else None,
               'media_res': (float(tro) / len(ativos)) if ativos else 0,
               'melhor': max(com_mov, key=lambda m: m['res']) if com_mov else None,
               'pior': min(com_mov, key=lambda m: m['res']) if com_mov else None,
               'meses': meses_g,
               'apos': sum(sub['RESULTADO APÓS INVESTIMENTOS']) if 'RESULTADO APÓS INVESTIMENTOS' in sub else None}
        # o que o painel interativo precisa (gráfico, raio-X do mês, para onde vai o dinheiro) — tudo já somado aqui
        f = lambda xs: [round(float(x), 2) for x in xs]
        grupos_p, contas_p = [], []
        for l in linhas:
            if l['tipo'] != 'grupo':
                continue
            g = l['g']
            grupos_p.append({'nome': g['grupo'], 'tipo': g['tipo'], 'meses': f(g['meses']), 'total': float(g['total'])})
            if g['tipo'] == 'P':
                for c in g['cats']:
                    for s in (c['subs'] or [c]):
                        nome = c['nome'] + (' · ' + s['nome'] if c['subs'] else '')
                        contas_p.append({'nome': nome, 'grupo': g['grupo'], 'meses': f(s['meses']), 'total': float(s['total'])})
        kpi['painel'] = {'meses': list(_DRE_MESES), 'rec': f(rb), 'desp': f(desp), 'res': f(ro),
                         'grupos': grupos_p, 'contas': contas_p, 'ini': mes_ini - 1, 'ano': ano}
    # % da receita bruta de cada grupo/conta (coluna nova da tabela)
    base_rb = kpi['rec'] if kpi and kpi['rec'] else None
    return render_template('financeiro/dre.html', linhas=linhas,
                           mes_ini=mes_ini, kpi=kpi, base_rb=base_rb,
                           grupos_todos=grupos_todos, grupos_sel=grupos_sel,
                           regime=regime,
                           fin_empresas=emps, sel_empresas=sel, emp_mapa=mapa,
                           centros=centros, centro_sel=centro_sel,
                           nota_centro=nota_centro, entre=entre,
                           ano=ano, anos=anos, meses=_DRE_MESES)


# nome curto do banco na janela de lançamentos do DRE (o extrato guarda o texto do arquivo: 'CCPI DO CERRADO DE GO')
_NOME_BANCO = {'237': 'Bradesco', '336': 'C6', '748': 'Sicredi', '260': 'Nubank', '364': 'Efí', '403': 'Cora', '348': 'XP',
               '323': 'Mercado Pago', '341': 'Itaú', '033': 'Santander', '104': 'Caixa', '001': 'Banco do Brasil',
               '077': 'Inter', '208': 'BTG', '422': 'Safra', '756': 'Sicoob'}


@financeiro.route('/financeiro/dre/lancamentos')
@permission_required('financeiro.dre')
def dre_lancamentos():
    """O que está lançado numa célula do DRE — a gaveta que abre ao clicar na tabela (19/11/2026). Mesmos filtros
    da tela (regime, ano, empresas, centro com rateio, entre empresas); mes=0 é o ano inteiro."""
    from models.fin_titulo import FinDre, FinCentroCusto
    regime = request.args.get('regime') if request.args.get('regime') in ('competencia', 'caixa') else 'caixa'
    try:
        ano = int(request.args.get('ano') or date.today().year)
        mes = int(request.args.get('mes') or 0)
    except ValueError:
        return jsonify(ok=False, erro='Mês ou ano inválido.'), 400
    if not 0 <= mes <= 12:
        mes = 0
    emps, sel, mapa = _empresas_ctx()
    entre = 'eliminar' if request.args.get('entre') == 'eliminar' else 'incluir'
    grupo = (request.args.get('grupo') or '').strip() or None
    conta = (request.args.get('conta') or '').strip() or None
    sub = request.args.get('sub')
    sub = sub.strip() if sub is not None and sub.strip() else None
    if not grupo:
        return jsonify(ok=False, erro='Escolha uma linha do DRE.'), 400
    # centro: o mesmo rateio da tela (_aplicar_centro)
    centros = FinCentroCusto.listar()
    craw = (request.args.get('centro') or '').strip()
    csel = int(craw) if craw.isdigit() and any(c['id'] == int(craw) for c in centros) else None
    aceitos, parte = None, {}
    if csel:
        ativos = [c for c in centros if c['ativo']]
        rateiam = {c['id'] for c in ativos if c['rateia']}
        n = len([c for c in ativos if not c['rateia']]) or 1
        aceitos = [csel] if csel in rateiam else [csel] + sorted(rateiam)
        parte = {} if csel in rateiam else {r: 1.0 / n for r in rateiam}
    rows = FinDre.titulos(ano, regime, sel, entre, mes or None, grupo, conta, sub, aceitos)
    from utils import bancos_logo
    hoje = date.today()
    itens, total = [], 0.0
    for r in rows:
        fr = parte.get(r['centro_custo_id'], 1.0)
        v = float(r['valor'] or 0) * fr
        total += v
        ext = None
        if r.get('extrato'):
            eid, banco, dia, vext, desc = (r['extrato'].split('|', 4) + ['', '', '', '', ''])[:5]
            cod = bancos_logo.codigo(banco)
            ext = {'id': eid, 'banco': _NOME_BANCO.get(cod, banco), 'data': dia, 'valor': vext, 'desc': desc,
                   'logo': bancos_logo.url(banco)}
        st = (r['status'] or '').lower()
        if st not in ('liquidado', 'cancelado', 'perdido'):
            st = 'vencido' if r['vencimento'] and r['vencimento'] < hoje else 'aberto'
        origem = 'Extrato' if ext else ('Programação' if r['programacao_id'] else (r['origem'] or 'Manual').capitalize())
        itens.append({'id': r['id'], 'data': r['data'].isoformat() if r['data'] else None,
                      'competencia': r['competencia'].strftime('%m/%Y') if r['competencia'] else '',
                      'pago_em': r['pago_em'].isoformat() if r['pago_em'] else None,
                      'vencimento': r['vencimento'].isoformat() if r['vencimento'] else None,
                      'valor': round(v, 2), 'parte': round(fr, 4) if fr != 1.0 else None,
                      'nome': r['contraparte_nome'] or '', 'descricao': r['descricao'] or '',
                      'conta': r['conta'], 'grupo': r['grupo'], 'status': st, 'origem': origem, 'extrato': ext,
                      'empresa': mapa.get(r['empresa_id'], '')})
    return jsonify(ok=True, itens=itens, total=round(total, 2), n=len(itens), limite=len(rows) >= 600,
                   regime=regime)


@financeiro.route('/financeiro/dre/equipe')
@permission_required('financeiro.dre')
def dre_equipe():
    """PAGAMENTOS DA EQUIPE (19/11/2026 — Anderson: "quando eu quisesse consultar quanto pago de ajuda de custo ter o
    relatório e comissão a mesma coisa"). Soma o que caiu nas contas que cada pessoa tem vinculadas em Configurações →
    Usuários → No DRE (salário, ajuda de custo, comissão), mês a mês, pela competência — o mesmo número do DRE."""
    from utils import usuario_dre
    ano_atual = date.today().year
    try:
        ano = int(request.args.get('ano') or ano_atual)
    except ValueError:
        ano = ano_atual
    papeis = dict(usuario_dre.PAPEIS)
    tipo = request.args.get('tipo') if request.args.get('tipo') in papeis else ''
    pessoa = int(request.args['pessoa']) if (request.args.get('pessoa') or '').isdigit() else None
    vinc = execute_query(
        """SELECT d.usuario_id, d.papel, d.categoria_id, u.nome
             FROM fin_usuario_dre d JOIN usuarios u ON u.id = d.usuario_id
            WHERE d.categoria_id IS NOT NULL ORDER BY u.nome""", fetch=True) or []
    pessoas = sorted({(v['usuario_id'], v['nome']) for v in vinc}, key=lambda x: x[1])
    usados = [v for v in vinc if (not tipo or v['papel'] == tipo) and (not pessoa or v['usuario_id'] == pessoa)]
    por_cat = {v['categoria_id']: v for v in usados}
    linhas, detalhe = {}, []
    tot_meses, tot_papel = [Decimal('0')] * 12, {p: Decimal('0') for p in papeis}
    if por_cat:
        marks = ','.join(['%s'] * len(por_cat))
        rows = execute_query(
            f"""SELECT t.id, t.categoria_id, t.competencia, t.valor, t.status,
                       COALESCE(t.descricao, t.contraparte_nome, '') AS descricao
                  FROM fin_titulos t
                 WHERE t.categoria_id IN ({marks}) AND YEAR(t.competencia) = %s AND t.status <> 'cancelado'
                 ORDER BY t.competencia DESC, t.id DESC""", tuple(por_cat) + (ano,), fetch=True) or []
        for r in rows:
            v = por_cat[r['categoria_id']]
            val, i = Decimal(str(r['valor'] or 0)), r['competencia'].month - 1
            ln = linhas.setdefault(v['usuario_id'], {'nome': v['nome'], 'meses': [Decimal('0')] * 12, 'total': Decimal('0'),
                                                    'papeis': {p: Decimal('0') for p in papeis}})
            ln['meses'][i] += val
            ln['total'] += val
            ln['papeis'][v['papel']] += val
            tot_meses[i] += val
            tot_papel[v['papel']] += val
            detalhe.append(dict(r, pessoa=v['nome'], papel=papeis[v['papel']]))
    sem_vinculo = execute_query(
        """SELECT u.id, u.nome FROM usuarios u
            WHERE u.situacao = 'ATIVO' AND NOT EXISTS (SELECT 1 FROM fin_usuario_dre d WHERE d.usuario_id = u.id)
            ORDER BY u.nome""", fetch=True) or []
    from models.fin_titulo import FinDre
    anos = FinDre.anos_com_dado()
    if ano_atual not in anos:
        anos.insert(0, ano_atual)
    return render_template('financeiro/dre_equipe.html', ano=ano, anos=anos, tipo=tipo, pessoa=pessoa, papeis=papeis,
                           pessoas=pessoas, linhas=sorted(linhas.values(), key=lambda l: -l['total']),
                           tot_meses=tot_meses, tot_papel=tot_papel, total=sum(tot_meses), detalhe=detalhe,
                           sem_vinculo=sem_vinculo, meses=_DRE_MESES)


# =======================================================================
# Fluxo de caixa projetado (Documento E, seção 6 / fase 9)
# =======================================================================
def _montar_fluxo(saldo_inicial, rows, hoje, dias):
    """Projeção diária a partir de hoje.

    Vencidos em aberto entram no PRIMEIRO dia (a cobrança deles é para já);
    a tela avisa quanto do primeiro dia é atraso. O que vence depois do
    horizonte não some: vira o rodapé "fora do horizonte".
    Devolve (linhas, resumo). Cada linha: data, entrada, saida, saldo,
    atrasado_e, atrasado_s. Só dias com movimento viram linha.
    """
    from collections import defaultdict
    limite = hoje + __import__('datetime').timedelta(days=dias)
    pordia = defaultdict(lambda: {'entrada': Decimal('0'), 'saida': Decimal('0'),
                                  'atrasado_e': Decimal('0'), 'atrasado_s': Decimal('0')})
    fora = {'entrada': Decimal('0'), 'saida': Decimal('0')}
    for r in rows:
        v = Decimal(str(r['total'] or 0))
        venc = r['vencimento']
        campo = 'entrada' if r['tipo'] == 'R' else 'saida'
        if venc > limite:
            fora[campo] += v
            continue
        dia = max(venc, hoje)              # vencido cai no primeiro dia
        pordia[dia][campo] += v
        if venc < hoje:
            pordia[dia]['atrasado_' + ('e' if r['tipo'] == 'R' else 's')] += v

    linhas = []
    saldo = saldo_inicial
    menor = {'saldo': saldo, 'data': hoje}
    primeiro_negativo = None
    for dia in sorted(pordia):
        m = pordia[dia]
        saldo = saldo + m['entrada'] - m['saida']
        linhas.append({'data': dia, 'saldo': saldo, **m})
        if saldo < menor['saldo']:
            menor = {'saldo': saldo, 'data': dia}
        if saldo < 0 and primeiro_negativo is None:
            primeiro_negativo = dia
    resumo = {'saldo_final': saldo, 'menor': menor,
              'primeiro_negativo': primeiro_negativo, 'fora': fora}
    return linhas, resumo


@financeiro.route('/financeiro/fluxo')
@permission_required('financeiro.fluxo')
def fluxo():
    from models.fin_titulo import FinFluxo
    try:
        dias = int(request.args.get('dias') or 30)
    except ValueError:
        dias = 30
    if dias not in (30, 60, 90):
        dias = 30
    hoje = date.today()
    emps, sel, mapa = _empresas_ctx()
    saldos = FinFluxo.saldos_vigentes(sel)
    saldo_total = sum((Decimal(str(x['valor'])) for x in saldos), Decimal('0'))
    linhas, resumo = _montar_fluxo(saldo_total,
                                   FinFluxo.abertos_por_vencimento(sel),
                                   hoje, dias)
    return render_template('financeiro/fluxo.html', linhas=linhas,
                           resumo=resumo, saldos=saldos,
                           saldo_total=saldo_total,
                           fin_empresas=emps, sel_empresas=sel, emp_mapa=mapa,
                           dias=dias, hoje=hoje)


@financeiro.route('/financeiro/fluxo/saldo', methods=['POST'])
@permission_required('financeiro.fluxo')
def fluxo_saldo():
    from models.fin_titulo import FinFluxo
    from models.fin_empresa import FinEmpresa
    empresa_raw = (request.form.get('empresa_id') or '').strip()
    if not empresa_raw.isdigit() or int(empresa_raw) not in FinEmpresa.ids_validos():
        flash('Escolha de qual empresa é o saldo.', 'danger')
        return redirect(url_for('financeiro.fluxo'))
    try:
        valor = _dec_form(request.form.get('valor'))
    except InvalidOperation:
        flash('Valor de saldo inválido.', 'danger')
        return redirect(url_for('financeiro.fluxo'))
    data = request.form.get('data') or date.today().isoformat()
    FinFluxo.registrar_saldo(data, valor, current_user.id, int(empresa_raw))
    registrar('escrita.informou_saldo', 'financeiro', tabela='fin_saldos',
              depois={'empresa_id': int(empresa_raw), 'data': data,
                      'valor': str(valor)})
    flash('Saldo registrado — a projeção parte dele agora.', 'success')
    return redirect(url_for('financeiro.fluxo'))


# =======================================================================
# Extrato bancário — importação OFX (Documento E, fase 4)
#
# Ordem combinada com o Anderson (20/08/2026): OFX -> Excel -> PDF sólidos
# primeiro; Pluggy (API agregadora) por último, como aposta com retaguarda.
# =======================================================================
def _cores_banco():
    """Cor da marca por banco_id, do catalogo de formatos. Falha nao derruba a
    tela: sem o mapa, o ponto do banco fica cinza e a tela segue."""
    try:
        from utils.extrato_formatos import cores
        return cores()
    except Exception:
        logger.exception('[extrato] catalogo de cores indisponivel; pontos em cinza.')
        return {}


@financeiro.route('/financeiro/extrato')
@permission_required('financeiro.extrato')
def extrato():
    from models.extrato_lancamento import ExtratoLancamento
    from models.fin_titulo import FinCentroCusto
    emps, sel, mapa = _empresas_ctx()

    def _um(chave, validos=None):
        v = (request.args.get(chave) or '').strip()
        return v if (not validos or v in validos) else ''

    filtros = dict(
        data_de=request.args.get('data_de') or '',
        data_ate=request.args.get('data_ate') or '',
        # Conta agora é MULTI: o mesmo nome de parâmetro, repetido.
        conta=[c for c in request.args.getlist('conta') if c.strip()],
        busca=(request.args.get('busca') or '').strip(),
        documento=(request.args.get('documento') or '').strip(),
        # Sem categoria e o PADRAO: o objetivo da tela e classificar.
        # "todos" e o valor explicito da aba Lancamentos.
        classif=_um('classif', ('sim', 'nao', 'conferir', 'todos')) or 'nao',
        tipo=_um('tipo', ('credito', 'debito')),
        categoria_id=_um('categoria_id'),
        centro_id=_um('centro_id'),
        vmin=(request.args.get('vmin') or '').strip(),
        vmax=(request.args.get('vmax') or '').strip())

    # O que vai para o SQL: vazio vira None; números viram número.
    args = {k: (v or None) for k, v in filtros.items()}
    for k in ('vmin', 'vmax'):
        try:
            args[k] = float(args[k]) if args[k] else None
        except ValueError:
            args[k] = None
    if args.get('categoria_id') and not str(args['categoria_id']).isdigit():
        args['categoria_id'] = None
    if args.get('centro_id') and args['centro_id'] != 'sem' \
            and not str(args['centro_id']).isdigit():
        args['centro_id'] = None
    if args.get('classif') == 'todos':
        args['classif'] = None
    args['empresa_ids'] = sel
    # Cada conta escolhida carrega as grafias que existem no extrato: o OFX
    # escreveu '2505/21921', o PDF '2505/21921-5'. O filtro procura por todas.
    args['conta_pares'] = ExtratoLancamento.contas_do_filtro(filtros['conta'], empresa_ids=sel)
    args['conta'] = None

    # Quantos filtros o usuário ligou — vira o selo do painel fechado.
    # O padrao (sem categoria) nao conta: selo permanente e ruido.
    ativos = sum(1 for k, v in filtros.items() if v and k != 'classif')
    if filtros['classif'] != 'nao':
        ativos += 1

    # A lista sai UMA vez e é agrupada por dia aqui: decidir "mudou o dia?"
    # no Jinja exigiria comparar a linha com a anterior, que foi o que
    # duplicou cabeçalho na tela de categorias quando a ordem veio torta.
    # Página de 50 (27/11/2026): a tela tentava desenhar 1.356 cartões de uma
    # vez — 50 mil pixels de altura e meio minuto para abrir. "Mostrar mais"
    # pede a página seguinte e a tela volta no mesmo lugar.
    try:
        pag = max(1, min(40, int(request.args.get('pag') or 1)))
    except ValueError:
        pag = 1
    limite = 50 * pag
    lancs = ExtratoLancamento.listar(limite=limite, **args)
    # A fila de transferências não respeita o filtro da tela: ela é uma
    # pendência do escritório, não um recorte do que se está olhando. Se
    # seguisse o filtro, ela desapareceria ao trocar de mês e ninguém a
    # resolveria.
    _pares = {r['par_estado']: int(r['n'] or 0) for r in (execute_query(
        "SELECT par_estado, COUNT(*) n FROM extrato_lancamentos "
        " WHERE par_estado IN ('casado', 'suspeito') GROUP BY par_estado",
        fetch=True) or [])}
    n_travados = sum(_pares.values())
    # As abas contam o filtro SEM a classificação: estando numa aba, as
    # outras continuam dizendo quanto têm.
    _sem_classif = dict(args, classif=None)
    _w, _p = ExtratoLancamento._where(**_sem_classif)
    _abas = execute_query(
        f"""SELECT COUNT(*) n, COALESCE(SUM(e.categoria_id IS NULL), 0) sem,
                   COALESCE(SUM(e.categoria_id IS NOT NULL), 0) com,
                   COALESCE(SUM(e.conferir = 1), 0) conf
              FROM extrato_lancamentos e WHERE {_w}""",
        tuple(_p), fetch=True, fetch_one=True) or {}
    contas_f = ExtratoLancamento.contas_filtro(empresa_ids=sel)
    # A faixa de contas filtra pela MESMA chave do filtro de Conta. O link
    # antigo ("ver só esta") mandava o número cru da conta, que o filtro não
    # reconhece — e a tela mostrava tudo de novo (27/11/2026).
    chave_conta = {}
    for o in contas_f:
        for v in o['variantes']:
            chave_conta[(o['empresa_id'], v)] = o['valor']
    painel_args = dict(args, classif=None, conta_pares=None)
    painel = ExtratoLancamento.por_conta_painel(**painel_args)
    # 04/12/2026 — Anderson: "as contas todas juntas ficam bagunçadas; abre
    # tudo, mas para chegar no banco clica a empresa". Sem empresa escolhida o
    # topo mostra um cartão por EMPRESA (soma das contas dela); com a empresa,
    # os cartões são os bancos dela.
    emp_cards = {}
    for c in painel or []:
        e = emp_cards.setdefault(c['empresa_id'], dict(
            empresa_id=c['empresa_id'], n=0, sem_cat=0, creditos=0.0, debitos=0.0, contas=[]))
        e['n'] += int(c['n'] or 0)
        e['sem_cat'] += int(c['sem_cat'] or 0)
        e['creditos'] += float(c['creditos'] or 0)
        e['debitos'] += float(c['debitos'] or 0)
        e['contas'].append(c)
    _ordem = {x['cliente_id']: i for i, x in enumerate(emps)}
    emp_cards = sorted(emp_cards.values(),
                       key=lambda e: (-e['sem_cat'], _ordem.get(e['empresa_id'], 999)))
    return render_template('financeiro/extrato.html',
                           emp_cards=emp_cards,
                           lancamentos=lancs,
                           n_travados=n_travados,
                           n_pares=_pares.get('casado', 0) // 2,
                           n_espera=_pares.get('suspeito', 0),
                           abas={k: int(v or 0) for k, v in _abas.items()},
                           pag=pag, chave_conta=chave_conta,
                           dias=ExtratoLancamento.por_dia(lancs),
                           totais=ExtratoLancamento.totais(**args),
                           # a faixa de CONTAS do topo: cada conta e quanto
                           # falta classificar nela (não segue o filtro de
                           # conta, senão as outras sumiriam da faixa)
                           por_conta_painel=painel,
                           # a cor da marca de cada banco vem do CATALOGO, nao
                           # do template: banco novo entra num lugar so
                           COR_BANCO=_cores_banco(),
                           contas=contas_f,
                           # apelido e agência vêm do CADASTRO de contas: o
                           # extrato guarda o nome cru do OFX, e o do Sicredi
                           # chega como "CCPI DO CERRADO DE GO".
                           contas_cad=ExtratoLancamento.contas_mapa(),
                           # resolve a conta tolerando a grafia e, se nao
                           # casar, nomeia o banco pelo codigo do arquivo
                           conta_de=ExtratoLancamento.conta_resolver(),
                           ler=ExtratoLancamento.ler_descricao,
                           doc_fmt=ExtratoLancamento.formatar_doc,
                           categorias=FinCategoria.listar(),
                           centros=FinCentroCusto.listar(),
                           # os grupos de empresa que ja existem no cadastro:
                           # a regra pode valer para o grupo inteiro, e quem
                           # entrar nele depois herda
                           grupos_emp=execute_query(
                               'SELECT g.id, g.nome, COUNT(r.cliente_id) AS n '
                               '  FROM grupos_clientes g '
                               '  LEFT JOIN cliente_grupo_relacao r ON r.grupo_id = g.id '
                               ' GROUP BY g.id, g.nome ORDER BY g.nome',
                               fetch=True) or [],
                           fin_empresas=emps, sel_empresas=sel, emp_mapa=mapa,
                           filtros_ativos=ativos, hoje=date.today(),
                           limite=limite, filtros=filtros)


def _volta_extrato(**padrao):
    """Volta para a MESMA visao do extrato de onde o gesto partiu.

    O referrer traz a aba e os filtros (classif=..., datas, conta); sem ele,
    cai no padrao do gesto. So a query e reaproveitada — o caminho e sempre
    o nosso, nunca o que veio de fora.
    """
    from urllib.parse import urlsplit
    ref = urlsplit(request.referrer or '')
    if ref.path.rstrip('/').endswith('/financeiro/extrato') and ref.query:
        return redirect(url_for('financeiro.extrato') + '?' + ref.query)
    return redirect(url_for('financeiro.extrato', **padrao))


@financeiro.route('/financeiro/extrato/importar', methods=['POST'])
@permission_required('financeiro.extrato')
def extrato_importar():
    from models.extrato_lancamento import ExtratoLancamento
    from models.fin_empresa import FinEmpresa
    from utils.ofx_parser import parse_ofx, chave_dedup, OfxInvalido
    empresa_raw = (request.form.get('empresa_id') or '').strip()
    if not empresa_raw.isdigit() or int(empresa_raw) not in FinEmpresa.ids_validos():
        flash('Escolha de qual empresa é a conta antes de importar.', 'warning')
        return _volta_extrato()
    empresa_id = int(empresa_raw)
    arquivos = [a for a in request.files.getlist('arquivos') if a and a.filename]
    if not arquivos:
        flash('Escolha ao menos um arquivo OFX (ou o PDF do C6).', 'warning')
        return _volta_extrato()

    from utils.extrato_pdf_c6 import (processar_pdf, senhas_candidatas,
                                      encaixar_ofx_em_pdf, aviso_ofx)
    from utils.extrato_formatos import ler_arquivo, ArquivoDesconhecido
    from utils.extrato_ingest import processar_lancamentos, conta_da_empresa_no_banco
    for arq in arquivos:
        ext = (arq.filename or '').lower().rsplit('.', 1)[-1]
        if ext in ('pdf', 'csv', 'xls', 'xlsx'):
            # PDF, CSV e planilha passam pelo despachante, que reconhece o
            # banco pelo conteúdo. O PDF abre com o CPF da empresa escolhida
            # (ou com a senha que estiver no nome do arquivo).
            try:
                from utils.db_helper import execute_query as _q
                dono = _q('SELECT cpf_cnpj FROM clientes WHERE id = %s',
                          (empresa_id,), fetch=True, fetch_one=True) or {}
                senhas = senhas_candidatas(arq.filename) if ext == 'pdf' else []
                if dono.get('cpf_cnpj'):
                    senhas.insert(0, dono['cpf_cnpj'])
                dados, formato = ler_arquivo(arq.filename, arq.read(), senhas)
            except ArquivoDesconhecido:
                flash(f'{arq.filename}: não é um extrato que eu saiba ler.', 'danger')
                continue
            except Exception:
                flash(f'{arq.filename}: não consegui ler este arquivo — me mande '
                      'ele que eu ajusto o leitor.', 'danger')
                continue
            if formato == 'comprovante':
                # 09/12/2026: comprovantes de boleto do Bradesco completam as linhas que a API trouxe
                from utils.bradesco_comprovante import aplicar as _aplicar_comp
                rc = _aplicar_comp(dados)
                msg = (f"{arq.filename}: {len(dados['comprovantes'])} comprovante(s); "
                       f"{len(rc['completados'])} linha(s) do extrato completada(s) com o nome de quem recebeu")
                if rc['ja_estavam']:
                    msg += f"; {rc['ja_estavam']} já estavam completas"
                if rc['sem_linha']:
                    msg += ('; ' + str(len(rc['sem_linha'])) + ' sem linha no extrato ainda (documento '
                            + ', '.join(c['documento'] for c in rc['sem_linha'][:8]) + ')')
                flash(msg, 'success' if rc['completados'] else 'warning')
                registrar('escrita.comprovante_extrato', 'financeiro', tabela='extrato_lancamentos',
                          depois={'arquivo': arq.filename,
                                  'ja_estavam': rc['ja_estavam'],
                                  'sem_linha': [c['documento'] for c in rc['sem_linha']],
                                  'completados': [{'id': f['id'], 'antes': f['antes'], 'depois': f['depois']}
                                                  for f in rc['completados']]})
                continue
            if formato in ('pdf-senha', 'pdf-outro', 'csv-outro'):
                flash(f'{arq.filename}: ' + ((dados or {}).get('motivo') or
                      'PDF com senha que não abriu com o CPF/CNPJ desta empresa.'), 'warning')
                continue
            lancs_ = dados.get('lancamentos') or []
            _com_id = sum(1 for l in lancs_ if l.get('fitid') or l.get('documento'))
            tem_ids = bool(lancs_) and _com_id >= 0.8 * len(lancs_)
            if not dados.get('conta'):
                # sem conta no arquivo: documentos já gravados, senão a única
                # conta desta empresa nesse banco (a empresa foi escolhida no form)
                from utils.extrato_ingest import conta_pelos_documentos
                ach = conta_pelos_documentos(lancs_)
                if ach and ach[0] == empresa_id:
                    dados['conta'] = ach[1]
                else:
                    reg, n = conta_da_empresa_no_banco(empresa_id, dados.get('banco_id'))
                    if not reg:
                        flash(f'{arq.filename}: o arquivo não diz de que conta é, e esta empresa tem '
                              f'{n} conta(s) cadastrada(s) nesse banco. Cadastre a conta (uma só, '
                              'ativa) em Contas e mande de novo — ou mande o OFX.', 'warning')
                        continue
                    from utils.extrato_ingest import conta_do_cadastro
                    dados['conta'] = conta_do_cadastro(reg)
            if tem_ids:
                r = processar_lancamentos(dados, empresa_id, arq.filename,
                                          usuario_id=current_user.id, origem=formato)
                msg = (f"{arq.filename}: {r['novos']} lançamento(s) novo(s), "
                       f"{r['repetidos']} já estavam")
                if r.get('encaixados'):
                    msg += f"; {r['encaixados']} encaixado(s) em lançamento(s) que o PDF já tinha criado"
                if r['classificados']:
                    msg += f"; {r['classificados']} já chegaram CLASSIFICADOS pela memorização"
                flash(msg, 'success' if r['novos'] else 'warning')
                registrar('escrita.importou_extrato', 'financeiro',
                          tabela='extrato_lancamentos',
                          depois={'empresa_id': empresa_id, 'arquivo': arq.filename,
                                  'banco': dados['banco'], 'conta': dados['conta'],
                                  'formato': formato, 'novos': r['novos'],
                                  'repetidos': r['repetidos']})
                continue
            r = processar_pdf(empresa_id, dados, arquivo=arq.filename,
                              usuario_id=current_user.id, dry=False)
            msg = (f"{arq.filename}: {r['novos']} lançamento(s) novo(s), "
                   f"{r['completadas']} descrição(ões) completada(s), "
                   f"{r['repetidos']} já estavam")
            if r['classificados']:
                msg += f"; {r['classificados']} já chegaram CLASSIFICADOS pela memorização"
            flash(msg, 'success' if (r['novos'] or r['completadas']) else 'warning')
            registrar('escrita.importou_extrato', 'financeiro',
                      tabela='extrato_lancamentos',
                      depois={'empresa_id': empresa_id, 'arquivo': arq.filename,
                              'banco': dados['banco'], 'conta': dados['conta'],
                              'formato': 'pdf', 'novos': r['novos'],
                              'completadas': r['completadas']})
            continue
        try:
            dados = parse_ofx(arq.read())
        except OfxInvalido as e:
            flash(f'{arq.filename}: {e}', 'danger')
            continue
        except Exception:
            flash(f'{arq.filename}: não consegui ler este arquivo — me mande '
                  'ele que eu ajusto o leitor.', 'danger')
            continue

        # chave de idempotência por lançamento; sem FITID, conta a repetição
        # do mesmo (data, valor, descrição, documento) DENTRO do arquivo.
        repeticoes, candidatos = {}, []
        for l in dados['lancamentos']:
            k = (l['data'], str(l['valor']), l['descricao'], l['documento'])
            n = repeticoes.get(k, 0)
            repeticoes[k] = n + 1
            h = chave_dedup(empresa_id, dados['banco'], dados['conta'], l, n)
            candidatos.append((h, l))

        vistos, unicos = set(), []
        for h, l in candidatos:               # FITID repetido no mesmo arquivo
            if h in vistos:
                continue
            vistos.add(h)
            unicos.append((h, l))
        ja_existiam = ExtratoLancamento.hashes_existentes([h for h, _ in unicos])
        novos = [(h, l) for h, l in unicos if h not in ja_existiam]
        # O PDF do C6 pode ter criado a linha antes: o OFX só encaixa o FITID.
        encaixados = 0
        if novos:
            novos, encaixados = encaixar_ofx_em_pdf(empresa_id, dados['banco'],
                                                    dados['conta'], novos)
        auto = 0
        if novos:
            ExtratoLancamento.inserir_lote(
                novos, dados['banco'], dados['conta'], arq.filename,
                current_user.id, empresa_id=empresa_id)
            # E2.4: os que casam com memorização já chegam classificados —
            # "nem precisa ter trabalho de encontrar".
            from models.extrato_lancamento import ExtratoMemorizacao
            from utils.db_helper import execute_query as _q
            marks = ','.join(['%s'] * len(novos))
            ids_rows = _q(f'SELECT id FROM extrato_lancamentos '
                          f'WHERE hash_dedup IN ({marks})',
                          tuple(h for h, _ in novos), fetch=True) or []
            auto = ExtratoMemorizacao.aplicar_em_ids([r['id'] for r in ids_rows])

        msg = (f"{arq.filename}: {len(novos)} lançamento(s) novo(s), "
               f"{len(unicos) - len(novos) - encaixados} já estavam (ignorados)")
        if encaixados:
            msg += f'; {encaixados} encaixado(s) em lançamento(s) que o PDF já tinha criado'
        if auto:
            msg += f'; {auto} já chegaram CLASSIFICADOS pela memorização'
        if dados.get('saldo'):
            sd = dados['saldo']
            quando = f" em {sd['data'][8:10]}/{sd['data'][5:7]}" if sd.get('data') else ''
            msg += (f". Saldo do arquivo: R$ {sd['valor']:,.2f}{quando} — "
                    "confira no Fluxo de Caixa se vale atualizar o saldo real.")
        flash(msg, 'success' if novos else 'warning')
        aviso = aviso_ofx(dados.get('banco_id'), dados.get('banco'))
        if aviso:
            flash(f'{arq.filename} entrou. {aviso}', 'info')
        registrar('escrita.importou_extrato', 'financeiro',
                  tabela='extrato_lancamentos',
                  depois={'empresa_id': empresa_id, 'arquivo': arq.filename,
                          'banco': dados['banco'],
                          'conta': dados['conta'], 'novos': len(novos),
                          'repetidos': len(unicos) - len(novos),
                          'encaixados': encaixados, 'aviso': aviso or None})
    return _volta_extrato()


# =======================================================================
# Contas bancárias e a fila de "de quem é esta conta?" (21/08/2026)
#
# A CONTA é a impressão digital da empresa: o roteador não pergunta nada a
# ninguém, lê a conta do arquivo e sabe de quem é. Aqui só se cadastra, se
# responde a pendência e se apaga um período para refazer.
# =======================================================================
def _contas_ctx():
    """Tudo o que a tela das contas bancárias usa (dado em JSON + cobrança). Desde 21/11/2026 as contas moram
    dentro de EMPRESAS (Anderson: "essa ABA Contas SOME, e vamos por ela dentro do das empresas"); a rota antiga
    /financeiro/contas leva para lá quem abre Empresas e continua de pé para quem só abre Contas."""
    from models.extrato_lancamento import FinContaBancaria, FinExtratoPendencia
    emps, sel, mapa = _empresas_ctx()
    # Órfã (chegou sem número no nome e com conta desconhecida) é sinal de
    # funcionário que não seguiu o combinado: só ADMIN vê, para cobrar.
    admin = bool(getattr(current_user, 'is_admin', None) and current_user.is_admin())
    from datetime import date as _date
    ano = int(request.args.get('ano') or _date.today().year)
    hoje = _date.today()
    from utils.extrato_formatos import catalogo, cores
    from utils.bancos_logo import logos_banco
    contas = FinContaBancaria.listar(empresa_ids=sel, apenas_ativas=False)
    cobertura = FinContaBancaria.cobertura(ano, sel)
    pendencias = FinExtratoPendencia.listar(empresa_ids=sel, ver_orfas=admin)

    # A tela é desenhada no navegador (abas, filtros, cartões — o mesmo
    # modelo do Status SEFAZ, aprovado em 04/10/2026). Daqui sai só o dado,
    # já pronto para JSON: data vira texto e nada de caminho do Dropbox.
    def _d(v):
        return v.isoformat() if hasattr(v, 'isoformat') else v
    dados = {
        'ano': ano,
        # 1º mês ainda NÃO fechado: no ano corrente é o mês de hoje; ano
        # passado tem os 12 fechados; ano futuro, nenhum.
        'mes_aberto': hoje.month if ano == hoje.year else (13 if ano < hoje.year else 1),
        'emps': [{'cliente_id': e['cliente_id'], 'apelido': e['apelido'],
                  'numero_cliente': e['numero_cliente'], 'tipo_pessoa': e.get('tipo_pessoa'),
                  'nome': e['nome_razao_social']} for e in emps],
        'contas': [{'id': c['id'], 'empresa_id': c['empresa_id'], 'banco_id': c['banco_id'],
                    'banco_nome': c['banco_nome'], 'agencia': c['agencia'], 'conta': c['conta'],
                    'apelido': c['apelido'], 'ativo': bool(c['ativo'])} for c in contas],
        'cobertura': [{'empresa_id': c['empresa_id'], 'banco': c['banco'], 'conta': c['conta'],
                       'conta_id': c.get('conta_id'), 'cadastrada': c['cadastrada'],
                       'meses': c['meses'], 'total': c['total'], 'ultimo': _d(c['ultimo'])}
                      for c in cobertura],
        'pend': [{'id': p['id'], 'arquivo': p['arquivo'], 'empresa_id': p['empresa_id'],
                  'numero_no_nome': p['numero_no_nome'], 'nome_razao_social': p.get('nome_razao_social'),
                  'banco_id': p['banco_id'], 'banco_nome': p['banco_nome'], 'agencia': p['agencia'],
                  'conta': p['conta'], 'qtd_lancamentos': p['qtd_lancamentos'], 'periodo': p['periodo'],
                  'motivo': p['motivo'], 'criado_em': _d(p['criado_em'])} for p in pendencias],
        'formatos': catalogo(),
        'cores': cores(),
        'logos': logos_banco(),
        'eh_admin': admin,
    }
    # 21/11/2026: saldo do banco de cada conta (gravado a cada extrato) e a conferência com os lançamentos
    from utils.conta_saldo import ultimos as _ult_saldo, conferir as _conferir_saldo, depois as _depois_saldo
    from utils.conta_saldo import invest_facil as _invest_facil
    _us = _ult_saldo([c['id'] for c in contas])
    _por_id = {c['id']: c for c in contas}
    for c in dados['contas']:
        u = _us.get(c['id'])
        if not u:
            continue
        c['saldo'] = {'valor': float(u['valor']), 'data': _d(u['data']), 'origem': u['origem']}
        # saldo de HOJE: o do banco + o que entrou depois (API do Bradesco/Efí/Cora, extratos sem saldo)
        try:
            dp = _depois_saldo(_por_id[c['id']], u)
        except Exception:
            dp = None
        c['saldo']['hoje'] = float(u['valor'] + (dp['valor'] if dp else 0))
        # 24/11/2026: o Bradesco guarda a sobra no Invest Fácil e o app dele mostra conta + Invest Fácil
        try:
            inv = float(_invest_facil(_por_id[c['id']]))
        except Exception:
            inv = 0.0
        if abs(inv) >= 0.005:
            c['saldo']['conta_hoje'] = c['saldo']['hoje']
            c['saldo']['invest'] = inv
            c['saldo']['hoje'] = round(c['saldo']['hoje'] + inv, 2)
        c['saldo']['n_depois'] = dp['n'] if dp else 0
        c['saldo']['ate'] = _d(dp['ate']) if dp and dp['ate'] else _d(u['data'])
        try:
            cf = _conferir_saldo(_por_id[c['id']], u)
        except Exception:
            cf = None
        if cf:
            c['saldo']['confere'] = {'ok': cf['ok'], 'dif': float(cf['diferenca']), 'de': _d(cf['de']), 'ate': _d(cf['ate'])}
    # Aba Cobrança (04/11/2026): as contas de cobrança (Efí) são cadastro, como a conta corrente
    from models.fin_cobranca import AMBIENTES, AVISA_POR, PROVEDORES, FinCobrancaConta
    from utils.acesso import pode_rota
    pode_cob = pode_rota('financeiro.cobranca')
    contas_cob = FinCobrancaConta.listar(empresa_ids=sel) if pode_cob else []
    dados['pode_cobranca'] = pode_cob
    dados['n_cobranca'] = len([c for c in contas_cob if c.get('ativo')])
    # Cobrança dentro do cartão da conta (15/11/2026): o que já está ligado e o que vem do cadastro
    dados['pode_ligar'] = pode_rota('financeiro.ligar_cobranca')
    if dados['pode_ligar']:
        from models.fin_cobranca import certificado_do_cadastro_info
        from utils.bradesco_boletos import config as _cfg_brad
        ligadas = FinCobrancaConta.da_conta_bancaria([c['id'] for c in contas])
        for c in dados['contas']:
            l = ligadas.get(c['id'])
            if l:
                cfg = _cfg_brad(l) if l['provedor'] == 'bradesco' else {}
                c['cob'] = {'id': l['id'], 'ativo': bool(l['ativo']), 'ambiente': l['ambiente'], 'provedor': l['provedor'],
                            'carteira': cfg.get('carteira'), 'conta': cfg.get('conta'), 'agencia': cfg.get('agencia'),
                            'testado_em': _d(l['testado_em']), 'teste': (l['teste_resultado'] or '')[:300]}
                if l['provedor'] == 'cora':                 # 18/11/2026: certificado próprio do app do Cora
                    from utils.cora_boletos import config as _cfg_cora
                    cc_ = _cfg_cora(l)
                    c['cob'].update({'cert_validade': cc_.get('cert_validade'), 'webhook': bool(cc_.get('webhook_id'))})
        certs = {}
        for e in emps:
            ci = certificado_do_cadastro_info(e['cliente_id'])
            if ci:
                certs[e['cliente_id']] = {'validade': _d(ci['validade'])}
        dados['certs'] = certs
        _ids = [e['cliente_id'] for e in emps] or [0]
        dados['cnpjs'] = {r['id']: r['cpf_cnpj'] or '' for r in execute_query(
            f"SELECT id, cpf_cnpj FROM clientes WHERE id IN ({','.join(['%s'] * len(_ids))})",
            tuple(_ids), fetch=True) or []}
        dados['url_ligar'] = url_for('financeiro.ligar_cobranca', fin_conta_id=0)
        dados['url_testar_cob'] = url_for('financeiro.testar_cobranca_da_conta', fin_conta_id=0)
        dados['url_puxar_ext'] = url_for('financeiro.puxar_extrato_da_conta', fin_conta_id=0)
        dados['url_cob_visivel'] = url_for('financeiro.cobranca_visivel_na_conta', fin_conta_id=0)
        from routes.financeiro_ligar_banco import contas_com_cobranca_visivel
        dados['cob_on'] = sorted(contas_com_cobranca_visivel())
        from utils.bradesco_extrato import ultimos as _ult_ext
        from utils.cora_extrato import ultimos as _ult_cora
        _ext = _ult_ext()
        _ext.update(_ult_cora())                          # 18/11/2026: o Cora guarda a puxada dele na chave dele
        for c in dados['contas']:
            if c.get('cob') and _ext.get(c['id']):
                x = _ext[c['id']]
                c['ext'] = {k: x.get(k) for k in ('em', 'lidos', 'novos', 'baixados', 'pendentes', 'erro')}
    return dict(dados=dados, ano=ano,
        contas=contas, fin_empresas=emps, sel_empresas=sel, emp_mapa=mapa,
        pode_cobranca=pode_cob, contas_cob=contas_cob,
        bancarias=FinContaBancaria.listar(empresa_ids=[e['cliente_id'] for e in emps], apenas_ativas=True),
        PROVEDORES=PROVEDORES, AMBIENTES=AMBIENTES, AVISA_POR=AVISA_POR, hoje=hoje,
        deps_envio=_deps_envio() if pode_cob else [],
        webhook_base=url_for('cobranca_webhook.efi', segredo='X', _external=True, _scheme='https').rsplit('X', 1)[0])




@financeiro.route('/financeiro/contas')
@permission_required('financeiro.extrato')
def contas():
    from utils.acesso import pode_rota
    if pode_rota('financeiro.empresas'):
        return redirect(url_for('financeiro.empresas', **{k: v for k, v in request.args.items() if k in ('ano',)}))
    return render_template('financeiro/contas.html', **_contas_ctx())


def _deps_envio():
    """Departamentos com e-mail para o "Envia por" da cobrança (14/11/2026: e-mail só no Departamento)."""
    try:
        from utils import email_caixas
        return email_caixas.departamentos_para_enviar()
    except Exception:
        logging.getLogger(__name__).exception('[contas] departamentos para enviar')
        return []


@financeiro.route('/financeiro/contas/nova', methods=['POST'])
@permission_required('financeiro.extrato')
def conta_nova():
    from models.fin_empresa import FinEmpresa
    from utils.extrato_ingest import registrar_conta, BANCOS
    f = request.form
    emp = (f.get('empresa_id') or '').strip()
    conta = (f.get('conta') or '').strip()
    banco_id = (f.get('banco_id') or '').strip()
    if not emp.isdigit() or int(emp) not in FinEmpresa.ids_validos():
        flash('Escolha a empresa dona da conta.', 'danger')
    elif not conta:
        flash('Informe o número da conta.', 'danger')
    else:
        nome_banco = BANCOS.get(banco_id.lstrip('0'), f.get('banco_nome') or '')
        novo = registrar_conta(
            int(emp), banco_id, nome_banco or None, conta,
            agencia=(f.get('agencia') or '').strip() or None,
            apelido=(f.get('apelido') or '').strip() or None,
            usuario_id=current_user.id)
        if novo:
            registrar('escrita.criou_conta_bancaria', 'financeiro',
                      tabela='fin_contas', registro_id=novo,
                      depois={'empresa_id': int(emp), 'banco': nome_banco,
                              'conta': conta})
            flash(f'Conta {conta} cadastrada — os extratos dela passam a entrar '
                  'sozinhos, com qualquer nome de arquivo.', 'success')
        else:
            flash('Essa conta já está cadastrada (talvez em outra empresa).',
                  'warning')
    return redirect(url_for('financeiro.contas'))


@financeiro.route('/financeiro/contas/<int:conta_id>/alternar', methods=['POST'])
@permission_required('financeiro.extrato')
def conta_alternar(conta_id):
    from models.extrato_lancamento import FinContaBancaria
    c = FinContaBancaria.get(conta_id)
    if not c:
        flash('Conta não encontrada.', 'danger')
    else:
        FinContaBancaria.set_ativa(conta_id, not c['ativo'])
        registrar('escrita.alternou_conta_bancaria', 'financeiro',
                  tabela='fin_contas', registro_id=conta_id,
                  depois={'ativo': not c['ativo']})
        flash('Conta reativada.' if not c['ativo'] else
              'Conta desativada — extratos dela voltam a ficar pendentes.',
              'success')
    return redirect(url_for('financeiro.contas'))


@financeiro.route('/financeiro/pendencias/<int:pid>/abrir-pdf', methods=['POST'])
@permission_required('financeiro.extrato')
def pendencia_abrir_pdf(pid):
    """PDF com senha que não abriu: alguém informa o CPF/CNPJ do titular (ou
    acabou de cadastrar o cliente) e o sistema tenta de novo, só neste
    arquivo. Abriu e a conta é conhecida → entra. Abriu e a conta é nova →
    a MESMA pendência vira a pergunta "de quem é esta conta?"."""
    from models.extrato_lancamento import FinExtratoPendencia
    from utils.extrato_pdf_c6 import guardar_senha_pdf
    import cron_extrato
    p = FinExtratoPendencia.get(pid)
    if not p:
        flash('Pendência não encontrada.', 'danger')
        return redirect(url_for('financeiro.contas'))
    doc = re.sub(r'\D', '', request.form.get('documento') or '')
    if doc:
        guardar_senha_pdf(p['arquivo'], doc)
    try:
        r = cron_extrato.processar_um(p['caminho'], usuario_id=current_user.id,
                                      senha_extra=doc or None)
    except Exception:
        logging.getLogger(__name__).exception('[extrato] falha ao reabrir %s', p['caminho'])
        r = {'ok': False, 'motivo': 'não consegui reler o arquivo agora'}
    if r.get('ok'):
        FinExtratoPendencia.resolver(pid)
        flash(f'O PDF abriu e entrou: {r["novos"]} lançamento(s) novo(s) e '
              f'{r.get("completadas") or 0} descrição(ões) completada(s) em '
              f'{r["empresa"]}.', 'success')
    elif r.get('previa'):
        pv = r['previa']
        FinExtratoPendencia.anotar(
            caminho=p['caminho'], arquivo=p['arquivo'], motivo=r['motivo'],
            empresa_id=p.get('empresa_id'), numero_no_nome=p.get('numero_no_nome'),
            banco_id=pv['banco_id'], banco_nome=pv['banco'], conta=pv['conta'],
            qtd=pv['qtd'], periodo=pv['periodo'])
        flash('O PDF abriu. A conta dele ainda não está cadastrada: diga de quem '
              'é logo abaixo e clique em Vincular e ler.', 'info')
    else:
        flash(r.get('motivo') or 'Não consegui reler o arquivo agora.', 'warning')
    registrar('escrita.tentou_abrir_pdf_extrato', 'financeiro',
              tabela='fin_extrato_pendencias', registro_id=pid,
              depois={'arquivo': p['arquivo'], 'abriu': bool(r.get('ok') or r.get('previa'))})
    return redirect(url_for('financeiro.contas'))


@financeiro.route('/financeiro/pendencias/<int:pid>/resolver', methods=['POST'])
@permission_required('financeiro.extrato')
def pendencia_resolver(pid):
    """Alguém disse de quem é a conta: cadastra e RELÊ o arquivo na hora."""
    from models.extrato_lancamento import FinExtratoPendencia
    from models.fin_empresa import FinEmpresa
    from utils.extrato_ingest import registrar_conta, BANCOS
    p = FinExtratoPendencia.get(pid)
    if not p:
        flash('Pendência não encontrada.', 'danger')
        return redirect(url_for('financeiro.contas'))
    emp = (request.form.get('empresa_id') or '').strip()
    if not emp.isdigit() or int(emp) not in FinEmpresa.ids_validos():
        flash('Escolha a empresa dona desta conta.', 'danger')
        return redirect(url_for('financeiro.contas'))

    conta = (request.form.get('conta') or p.get('conta') or '').strip()
    if not conta:
        flash('Informe o número da conta (o arquivo não trouxe).', 'danger')
        return redirect(url_for('financeiro.contas'))

    novo = registrar_conta(
        int(emp), p.get('banco_id'),
        BANCOS.get(str(p.get('banco_id') or '').lstrip('0'), p.get('banco_nome')),
        conta, agencia=(request.form.get('agencia') or p.get('agencia') or '').strip() or None,
        usuario_id=current_user.id)
    registrar('escrita.resolveu_pendencia_extrato', 'financeiro',
              tabela='fin_extrato_pendencias', registro_id=pid,
              depois={'empresa_id': int(emp), 'conta': conta,
                      'arquivo': p['arquivo']})

    # relê SÓ o arquivo desta pendência — nunca a pasta inteira. Quem responde
    # uma pergunta não pode mexer no que não foi perguntado.
    import cron_extrato
    try:
        r = cron_extrato.processar_um(p['caminho'], usuario_id=current_user.id)
    except Exception:
        logging.getLogger(__name__).exception('[extrato] falha ao reler %s',
                                              p['caminho'])
        r = {'ok': False, 'motivo': 'não consegui reler o arquivo agora'}
    FinExtratoPendencia.resolver(pid)
    if r.get('ok') and r.get('formato') == 'pdf':
        flash(f'Conta {conta} cadastrada e o PDF do C6 entrou: {r["novos"]} '
              f'lançamento(s) novo(s) e {r.get("completadas") or 0} descrição(ões) '
              f'completada(s) em {r["empresa"]}. Os próximos meses entram '
              'sozinhos, em PDF ou OFX.', 'success')
    elif r.get('ok'):
        flash(f'Conta {conta} cadastrada e o arquivo entrou: {r["novos"]} '
              f'lançamento(s) de {r["empresa"]}. Os próximos meses entram '
              'sozinhos, com qualquer nome de arquivo.', 'success')
        if r.get('aviso'):
            flash(r['aviso'], 'info')
    else:
        flash(f'Conta {conta} cadastrada. O arquivo não entrou agora '
              f'({r.get("motivo")}) — ele entra no próximo ciclo.', 'warning')
    return redirect(url_for('financeiro.contas'))


@financeiro.route('/financeiro/pendencias/<int:pid>/fora', methods=['POST'])
@permission_required('financeiro.extrato')
def pendencia_fora(pid):
    """"Não é do grupo" (21/11/2026 — Anderson: "ficou uma conta que não é do nosso GRUPO... por que ela aparece
    aqui?"): o arquivo sai da _ENTRADA para _FORA_FINANCEIRO (nada é apagado) e, se o arquivo traz a conta, ela
    fica lembrada: os próximos extratos dela não perguntam mais. O Contábil parte daqui quando ler extrato de cliente."""
    from models.extrato_lancamento import FinExtratoPendencia
    from utils.dropbox_sync import _service
    from utils.extrato_ingest import marcar_fora, mover_para_fora
    p = FinExtratoPendencia.get(pid)
    volta = redirect(url_for('financeiro.empresas') + '#mePend')
    if not p:
        flash('Esse arquivo não está mais esperando.', 'warning')
        return volta
    if p.get('conta'):
        try:
            marcar_fora(p.get('banco_id'), p.get('banco_nome'), p['conta'], p['arquivo'], current_user.id)
        except Exception:
            logging.getLogger(__name__).exception('[extrato] não consegui lembrar a conta fora do grupo')
            flash('Não consegui guardar a conta como fora do grupo agora. Tente de novo em instantes.', 'danger')
            return volta
    try:
        movido = mover_para_fora(_service, p['caminho'])
    except Exception:
        logging.getLogger(__name__).exception('[extrato] falha ao mover %s', p['caminho'])
        movido = False
    FinExtratoPendencia.resolver(pid)
    registrar('escrita.extrato_fora_do_grupo', 'financeiro', tabela='fin_extrato_pendencias', registro_id=pid,
              depois={'arquivo': p['arquivo'], 'banco': p.get('banco_nome'), 'conta': p.get('conta')})
    if p.get('conta'):
        flash(f'Conta {p["conta"]} ({p.get("banco_nome") or "banco"}) marcada como fora do grupo: '
              + ('o arquivo foi para a pasta _FORA_FINANCEIRO e ' if movido else '')
              + 'os próximos extratos dela não aparecem mais aqui.', 'success')
    else:
        flash('Arquivo tirado da fila' + (': está na pasta _FORA_FINANCEIRO.' if movido else '.'), 'success')
    return volta


@financeiro.route('/financeiro/extrato/apagar-periodo', methods=['POST'])
@permission_required('financeiro.extrato')
def extrato_apagar_periodo():
    """Errou? Apaga o período daquela conta e manda o arquivo de novo.

    É a alternativa combinada ao "desfazer" — a idempotência garante que
    reenviar o mesmo arquivo recria exatamente o que foi apagado.
    """
    from utils.db_helper import execute_query as _q
    f = request.form
    emp = (f.get('empresa_id') or '').strip()
    de, ate = (f.get('de') or '').strip(), (f.get('ate') or '').strip()
    conta = (f.get('conta') or '').strip()
    if not emp.isdigit() or not de or not ate:
        flash('Escolha a empresa e o período a apagar.', 'danger')
        return _volta_extrato()

    cond = ['empresa_id = %s', 'data BETWEEN %s AND %s']
    params = [int(emp), de, ate]
    if conta:
        cond.append("CONCAT(COALESCE(banco,''), ' · ', COALESCE(conta,'')) = %s")
        params.append(conta)
    where = ' AND '.join(cond)

    quantos = (_q(f'SELECT COUNT(*) AS n FROM extrato_lancamentos WHERE {where}',
                  tuple(params), fetch=True, fetch_one=True) or {}).get('n', 0)
    if not quantos:
        flash('Nenhum lançamento nesse período/conta — nada foi apagado.',
              'warning')
        return _volta_extrato()

    _q(f'DELETE FROM extrato_lancamentos WHERE {where}', tuple(params))
    registrar('escrita.apagou_periodo_extrato', 'financeiro',
              tabela='extrato_lancamentos',
              antes={'empresa_id': int(emp), 'de': de, 'ate': ate,
                     'conta': conta or 'todas', 'apagados': quantos})
    flash(f'{quantos} lançamento(s) apagados de {de} a {ate}. Mande o arquivo '
          'para a pasta de novo — ele entra limpo.', 'success')
    return _volta_extrato()


# =======================================================================
# Classificação + memorização do extrato (E2.4)
# =======================================================================
@financeiro.route('/financeiro/extrato/<int:lanc_id>/classificar', methods=['POST'])
@permission_required('financeiro.extrato')
def extrato_classificar(lanc_id):
    from models.extrato_lancamento import ExtratoLancamento, ExtratoMemorizacao
    from utils.extrato_par import motivo_trava
    f = request.form
    lanc = ExtratoLancamento.get(lanc_id)
    if not lanc:
        flash('Lançamento não encontrado.', 'danger')
        return _volta_extrato()
    # A TRAVA vem antes de tudo: ponta de transferência não se classifica
    # sozinha. Recusar aqui, e não avisar, é o ponto — classificar um lado só
    # conta o mesmo dinheiro duas vezes, e foi o que o Anderson viu inflar os
    # cartões em R$ 1,9 milhão.
    trava = motivo_trava(lanc) or ExtratoLancamento.aguardando_nome(lanc)
    if trava:
        flash(trava, 'warning')
        return _volta_extrato()
    cat_raw = (f.get('categoria_id') or '').strip()
    cat = next((c for c in FinCategoria.listar() if str(c['id']) == cat_raw), None)
    if not cat:
        flash('Escolha a categoria.', 'danger')
        return _volta_extrato()
    # Crédito é receita, débito é despesa. TRANSFERÊNCIA vale nos dois
    # sentidos (é dinheiro seu andando de conta) e INVESTIMENTO vale na
    # saída — sem isso o extrato não tinha como classificar nenhum dos dois,
    # e é justamente aqui que eles aparecem.
    esperado = 'R' if lanc['valor'] >= 0 else 'P'
    aceitos = {esperado, 'T'} | ({'I'} if esperado == 'P' else set())
    if cat['tipo'] not in aceitos:
        flash(('Este lançamento é um CRÉDITO — escolha receita ou transferência.'
               if esperado == 'R' else
               'Este lançamento é um DÉBITO — escolha despesa, investimento '
               'ou transferência.'), 'danger')
        return _volta_extrato()
    centro_raw = (f.get('centro_custo_id') or '').strip()
    centro = int(centro_raw) if centro_raw.isdigit() else None

    virar_regra = f.get('memorizar') == 'on'
    retroagir = f.get('retroagir') == 'on'
    mem_id = None
    varridos = 0
    aviso = None

    if virar_regra:
        d = _regra_do_form(f, lanc)
        if not d['termos'] or len(' '.join(d['termos'])) < 4:
            flash('A regra precisa de pelo menos um trecho com 4 letras.', 'danger')
            return _volta_extrato()
        if d['escopo'] == 'lista' and not d['empresas']:
            flash('Escolha ao menos uma empresa para a regra.', 'danger')
            return _volta_extrato()
        if d['escopo'] == 'grupo' and not d['grupo_id']:
            flash('Escolha o grupo de empresas.', 'danger')
            return _volta_extrato()

        mem_id = ExtratoMemorizacao.criar(
            d['termos'], cat['id'], centro,
            empresa_id=lanc.get('empresa_id'),
            conta=d['conta'], sinal=d['sinal'], valor_exato=d['valor_exato'],
            escopo=d['escopo'], grupo_id=d['grupo_id'], empresas=d['empresas'],
            aplicar=d['aplicar'], criado_por=current_user.id)

        if mem_id:
            registrar('escrita.criou_regra_extrato', 'financeiro',
                      tabela='fin_extrato_memorizacoes', registro_id=mem_id,
                      depois={'termos': d['termos'], 'categoria': cat['nome'],
                              'centro_custo_id': centro, 'conta': d['conta'],
                              'sinal': d['sinal'], 'valor_exato': d['valor_exato'],
                              'escopo': d['escopo'], 'grupo_id': d['grupo_id'],
                              'empresas': sorted(d['empresas']),
                              'aplicar': d['aplicar'], 'retroagiu': retroagir})
            # O passado so e tocado quando a pessoa pediu.
            if retroagir:
                varridos = ExtratoMemorizacao.aplicar_retroativa(mem_id)
        else:
            aviso = ('Já existe uma regra ativa idêntica — com os mesmos '
                     'trechos, as mesmas condições e o mesmo alcance. Este '
                     'lançamento foi classificado, mas nenhuma regra nova '
                     'nasceu.')

    # ---- O TÍTULO (degrau 6). Três saídas, e transferência não tem título:
    # não é obrigação, é dinheiro andando entre contas próprias.
    titulo_acao = (f.get('titulo_acao') or 'nao').strip()
    conciliou, titulo_msg = None, ''
    if titulo_acao in ('criar', 'casar') and cat['tipo'] != 'T':
        from datetime import date as _date
        leitura = ExtratoLancamento.ler_descricao(lanc['descricao'])
        if titulo_acao == 'criar':
            comp_raw = (f.get('titulo_competencia') or '').strip()  # AAAA-MM
            try:
                ano, mes = comp_raw.split('-')[:2]
                competencia = _date(int(ano), int(mes), 1)
            except (ValueError, AttributeError):
                competencia = lanc['data'].replace(day=1)
            okc, motivo, tid = ExtratoLancamento.conciliar(
                lanc, criar={'competencia': competencia,
                             'contraparte_nome': leitura['nome'] or cat['nome'],
                             'contraparte_doc': leitura['doc'],
                             'categoria_id': cat['id'],
                             'centro_custo_id': centro},
                usuario_id=current_user.id)
        else:
            tid_raw = (f.get('titulo_id') or '').strip()
            okc, motivo, tid = ExtratoLancamento.conciliar(
                lanc, titulo_id=int(tid_raw) if tid_raw.isdigit() else None,
                usuario_id=current_user.id)
        if okc:
            conciliou = tid
            registrar('escrita.conciliou_extrato', 'financeiro',
                      tabela='fin_titulos', registro_id=tid,
                      depois={'lancamento_id': lanc_id, 'acao': titulo_acao,
                              'valor': float(lanc['valor'])})
            titulo_msg = (' Título criado já quitado.' if titulo_acao == 'criar'
                          else ' Baixa registrada no título.')
        else:
            flash(f'A classificação valeu, mas o título não: {motivo}', 'warning')

    # ---- "ISSO SE REPETE?" (degrau 7). So com titulo no gesto: programacao
    # gera titulo todo mes, e sem titulo agora nao ha o que repetir.
    repete = (f.get('repete') or '').strip()
    # ...e SO quando o gesto memorizou. "So este lancamento" quer dizer unico:
    # a tela ja nao pergunta, e esta trava impede que uma aba velha ou um POST
    # fora de ordem crie a programacao assim mesmo (02/09/2026 — o Anderson
    # achou: o Como dizia unico e o Repete? criava conta mensal).
    if conciliou and repete in ('fixa', 'variavel') and virar_regra:
        from datetime import date as _date
        leitura = ExtratoLancamento.ler_descricao(lanc['descricao'])
        nome_prog = (leitura['nome'] or cat['nome'])[:255]
        tipo_prog = 'R' if lanc['valor'] >= 0 else 'P'
        # Ja existe programacao ATIVA para a mesma contraparte, mesmo tipo e
        # mesma empresa? Criar outra faria gerar_mes duplicar a conta.
        dup = execute_query(
            'SELECT id FROM fin_programacoes '
            ' WHERE ativo = 1 AND empresa_id = %s AND tipo = %s '
            '   AND contraparte_nome = %s',
            (lanc.get('empresa_id'), tipo_prog, nome_prog),
            fetch=True, fetch_one=True)
        if dup:
            # Aviso, não alerta: nada falhou. A programação que existe é a
            # que vale, e criar outra faria o gerar_mes duplicar a conta.
            flash(f'Já existe programação ativa para "{nome_prog}" — '
                  'a que existe continua valendo.', 'info')
        else:
            d = lanc['data']
            # inicio no MES SEGUINTE: o titulo deste mes acabou de nascer na
            # conciliacao; comecar neste mes faria gerar_mes duplicar.
            inicio = (_date(d.year + 1, 1, 1) if d.month == 12
                      else _date(d.year, d.month + 1, 1))
            pid = FinProgramacao.criar(
                empresa_id=lanc.get('empresa_id'), tipo=tipo_prog,
                descricao=nome_prog, contraparte_nome=nome_prog,
                categoria_id=cat['id'],
                valor_esperado=abs(float(lanc['valor'])),
                dia_vencimento=d.day,
                variavel=(repete == 'variavel'), inicio=inicio,
                contraparte_doc=leitura['doc'] or None,
                centro_custo_id=centro)
            if pid and pid is not True:
                registrar('escrita.criou_programacao', 'financeiro',
                          tabela='fin_programacoes', registro_id=pid,
                          depois={'contraparte': nome_prog,
                                  'valor_esperado': abs(float(lanc['valor'])),
                                  'dia_vencimento': d.day,
                                  'variavel': repete == 'variavel',
                                  'inicio': str(inicio), 'origem': 'extrato'})
                titulo_msg += (
                    f' Programação criada: todo dia {d.day}'
                    + (', valor variável.' if repete == 'variavel'
                       else f', {abs(float(lanc["valor"])):.2f} esperados.'))

    ok = ExtratoLancamento.classificar(lanc_id, cat['id'], centro, mem_id)
    if ok and mem_id:
        # A regra acabou de classificar este lancamento: conta como uso. Sem
        # isto ela aparece como "nunca usada" na tela logo depois de nascer.
        ExtratoMemorizacao.contar_uso(mem_id)
    if ok:
        registrar('escrita.classificou_extrato', 'financeiro',
                  tabela='extrato_lancamentos', registro_id=lanc_id,
                  depois={'categoria': cat['nome'], 'centro_custo_id': centro,
                          'regra_id': mem_id})
        # A FRASE tem UMA cabeca, e o numero que abre e o TOTAL. Antes cada
        # pedaco colava a sua parte no fim e sobrava para a pessoa somar: a
        # tela dizia "3 antigos" (contando o proprio da tela), a frase dizia
        # "2 antigos", e o total — 3 classificacoes — nao aparecia em lugar
        # nenhum. (02/09/2026, achado pelo Anderson.)
        aprovar = f.get('aplicar') == 'aprovar'
        # varridos conta TODOS os que a regra pegou, inclusive este; os outros
        # sao os que a pessoa nao estava vendo.
        antigos = max(0, varridos - 1) if (mem_id and retroagir) else 0
        partes = []
        if antigos and not aprovar:
            partes.append(
                '%d lançamentos classificados em "%s" — este e mais %s.'
                % (antigos + 1, cat['nome'],
                   'um que já estava no extrato' if antigos == 1
                   else '%d que já estavam no extrato' % antigos))
        else:
            partes.append('Classificado em "%s".' % cat['nome'])
            # Regra de APROVACAO nao deixa os antigos prontos: eles nascem
            # preenchidos e marcados. Chamar isso de "classificado" seria
            # mentir no numero.
            if antigos:
                partes.append(
                    'Mais %s preenchido%s e marcado%s "a conferir".'
                    % ('um antigo foi' if antigos == 1
                       else '%d antigos foram' % antigos,
                       '' if antigos == 1 else 's', '' if antigos == 1 else 's'))
        if titulo_msg.strip():
            partes.append(titulo_msg.strip())
        if mem_id:
            partes.append('Regra criada: os próximos %s.'
                          % ('vão pedir sua conferência' if aprovar
                             else 'entram sozinhos'))
            if retroagir and not antigos:
                partes.append('Nenhum lançamento antigo se encaixou.')
        flash(' '.join(partes), 'success')
        if aviso:
            flash(aviso, 'warning')
    else:
        flash('Erro ao classificar.', 'danger')
    return _volta_extrato()


def _regra_do_form(f, lanc):
    """Le do formulario o desenho da regra. Um lugar so, porque a previa e a
    gravacao TEM de ler igual — senao a tela mostra um numero e grava outro."""
    termos = [t.strip() for t in f.getlist('termo') if t and t.strip()]
    if not termos:
        um = (f.get('termos') or '').strip()
        termos = [um] if um else []

    escopo = (f.get('escopo') or 'empresa').strip()
    grupo_raw = (f.get('grupo_id') or '').strip()
    empresas = [int(e) for e in f.getlist('empresa') if str(e).isdigit()]

    valor_raw = (f.get('valor_exato') or '').strip()
    try:
        valor = abs(float(valor_raw.replace('.', '').replace(',', '.'))) if valor_raw else None
    except ValueError:
        valor = None

    return {
        'termos': termos,
        'conta': (f.get('conta') or '').strip() or None,
        'sinal': (f.get('sinal') or '').strip().upper()[:1] or None,
        'valor_exato': valor,
        'escopo': escopo if escopo in ('empresa', 'lista', 'grupo') else 'empresa',
        'grupo_id': int(grupo_raw) if grupo_raw.isdigit() else None,
        'empresas': empresas,
        'aplicar': 'aprovar' if (f.get('aplicar') or '') == 'aprovar' else 'direto',
        'empresa_id': lanc.get('empresa_id') if lanc else None,
    }


@financeiro.route('/financeiro/extrato/<int:lanc_id>/confirmar',
                  methods=['POST'])
@permission_required('financeiro.extrato')
def extrato_confirmar(lanc_id):
    """O humano diz "era isso mesmo". A classificacao e o vinculo com a
    regra ficam — confirmar nao e reclassificar."""
    from models.extrato_lancamento import ExtratoLancamento
    if ExtratoLancamento.confirmar(lanc_id):
        # O aval humano chegou: agora o titulo pode nascer — "quando for
        # aparecendo vai informando no DRE" (Anderson, 27/08).
        lanc = ExtratoLancamento.get(lanc_id)
        resultado = ExtratoLancamento.conciliar_automatico(
            lanc, usuario_id=current_user.id) if lanc else 'pulado'
        registrar('escrita.confirmou_extrato', 'financeiro',
                  tabela='extrato_lancamentos', registro_id=lanc_id,
                  depois={'conferir': False, 'titulo': resultado})
        flash('Confirmado.' + (' Título criado — já está no DRE.'
                               if resultado == 'criou' else
                               (' Baixa registrada no título.'
                                if resultado == 'casou' else '')), 'success')
    else:
        flash('Este lançamento não estava aguardando conferência.', 'warning')
    return _volta_extrato(classif='conferir')


@financeiro.route('/financeiro/extrato/regra/<int:mem_id>/confirmar-todos',
                  methods=['POST'])
@permission_required('financeiro.extrato')
def extrato_confirmar_todos(mem_id):
    """A regra acertou em todos os que deixou esperando."""
    from models.extrato_lancamento import ExtratoLancamento
    # os ids ANTES de limpar a marca: depois nao ha mais como saber quais eram
    alvos = execute_query(
        'SELECT id FROM extrato_lancamentos '
        ' WHERE memorizacao_id = %s AND conferir = 1', (mem_id,), fetch=True) or []
    n = ExtratoLancamento.confirmar_da_regra(mem_id)
    # o aval veio para todos: cada um concilia e entra no DRE
    titulos = {'criou': 0, 'casou': 0, 'pulado': 0, 'erro': 0}
    for a in alvos:
        lanc = ExtratoLancamento.get(a['id'])
        if lanc:
            titulos[ExtratoLancamento.conciliar_automatico(
                lanc, usuario_id=current_user.id)] += 1
    registrar('escrita.confirmou_extrato_lote', 'financeiro',
              tabela='fin_extrato_memorizacoes', registro_id=mem_id,
              depois={'confirmados': n, 'titulos': titulos})
    flash(f'{n} lançamento(s) confirmados.' if n
          else 'Nenhum lançamento desta regra aguardava conferência.',
          'success' if n else 'warning')
    return _volta_extrato(classif='conferir')


@financeiro.route('/financeiro/extrato/<int:lanc_id>/sugestoes')
@permission_required('financeiro.extrato')
def extrato_sugestoes(lanc_id):
    """O que o sistema propoe para este lancamento, com a contagem real."""
    from models.extrato_lancamento import ExtratoLancamento, RegraExtrato
    lanc = ExtratoLancamento.get(lanc_id)
    if not lanc:
        return jsonify(ok=False, msg='Lançamento não encontrado.'), 404
    leitura = ExtratoLancamento.ler_descricao(lanc['descricao'])
    return jsonify(
        ok=True,
        lancamento={
            'id': lanc['id'],
            'descricao': ExtratoLancamento.corrigir_acento(lanc['descricao']),
            'nome': leitura['nome'], 'doc': leitura['doc'],
            'valor': float(lanc['valor']), 'conta': lanc['conta'] or '',
            # o apelido do CADASTRO, nao o nome cru do OFX: a lista ja mostra
            # "Sicredi", e o assistente mostrando "CCPI DO CERRADO DE GO"
            # pareceria outra conta
            'banco': (ExtratoLancamento.contas_mapa()
                      .get(str(lanc['conta'] or ''), {})
                      .get('apelido') or lanc['banco'] or ''),
            'data': lanc['data'].strftime('%d/%m/%Y') if lanc.get('data') else '',
        },
        sugestoes=_sugestoes_do_lote(lanc, RegraExtrato.sugestoes(lanc)))


def _sugestoes_do_lote(lanc, sugestoes):
    """No LOTE, so entra a proposta que casa com TODOS os selecionados.

    Uma regra que pega 2 dos 3 marcados nao e a regra que a pessoa acha que
    esta criando — e o terceiro voltaria amanha para classificar de novo. A
    checagem usa ``RegraExtrato.casa``, o mesmo juiz que aplica, e nao uma
    comparacao de texto escrita aqui.
    """
    from models.extrato_lancamento import RegraExtrato
    bruto = (request.args.get('lote') or '').strip()
    ids = [int(i) for i in bruto.split(',') if i.strip().isdigit()]
    ids = [i for i in ids if i != lanc['id']]
    if not ids:
        return sugestoes

    marks = ','.join(['%s'] * len(ids))
    outros = execute_query(
        f'SELECT id, descricao, valor, conta, empresa_id, categoria_id '
        f'  FROM extrato_lancamentos WHERE id IN ({marks})',
        tuple(ids), fetch=True) or []
    if not outros:
        return sugestoes

    def casa_com_todos(termos):
        # empresa_id VAZIO de proposito: `empresas_da` devolve None e a
        # checagem fica so no TEXTO. O alcance por empresa e pergunta do
        # passo Empresas, mais adiante — nao cabe filtrar por ele aqui.
        falsa = {'id': 0, 'termos': termos, 'ativo': 1, 'escopo': 'empresa',
                 'grupo_id': None, 'empresa_id': None,
                 'conta': None, 'sinal': None, 'valor_exato': None}
        return all(RegraExtrato.casa(falsa, o, None) for o in outros)

    return [s for s in sugestoes if casa_com_todos(s['termos'])]


@financeiro.route('/financeiro/extrato/<int:lanc_id>/titulos-candidatos')
@permission_required('financeiro.extrato')
def extrato_titulos_candidatos(lanc_id):
    """Titulos em aberto que podem ser este pagamento — o melhor primeiro."""
    from models.extrato_lancamento import ExtratoLancamento
    lanc = ExtratoLancamento.get(lanc_id)
    if not lanc:
        return jsonify(ok=False, msg='Lançamento não encontrado.'), 404
    cands = ExtratoLancamento.titulos_candidatos(lanc)
    return jsonify(ok=True, candidatos=[{
        'id': t['id'],
        'quem': t['contraparte_nome'],
        'descricao': (t['descricao'] or '')[:60],
        'categoria': '%s · %s' % (t['categoria_grupo'], t['categoria_nome']),
        'competencia': t['competencia'].strftime('%m/%Y') if t['competencia'] else '',
        'vencimento': t['vencimento'].strftime('%d/%m/%Y') if t['vencimento'] else '',
        'saldo': float(t['valor']) - float(t['valor_baixado'] or 0),
    } for t in cands])


@financeiro.route('/financeiro/extrato/regra/previa', methods=['POST'])
@permission_required('financeiro.extrato')
def extrato_regra_previa():
    """Quantos lancamentos ESTA regra pegaria — antes de gravar nada.

    Devolve tambem quantos ja tem categoria: sao os que a regra NAO vai
    mexer, e some-los ao total seria prometer o que nao vai acontecer.
    """
    from models.extrato_lancamento import ExtratoLancamento, RegraExtrato
    lanc_raw = (request.form.get('lancamento_id') or '').strip()
    lanc = ExtratoLancamento.get(int(lanc_raw)) if lanc_raw.isdigit() else None
    d = _regra_do_form(request.form, lanc)
    if not d['termos']:
        return jsonify(ok=True, n=0, livres=0, ocupados=0, saidas=0,
                       entradas=0, exemplos=[])

    falsa = dict(d, id=0, ativo=1)
    todos = RegraExtrato.preve(falsa, so_sem_categoria=False)
    livres = [a for a in todos if not a['categoria_id']]
    saidas = sum(1 for a in livres if float(a['valor'] or 0) < 0)
    # ANTIGOS e o que a pessoa realmente ve como "os outros": o lancamento
    # aberto no assistente esta em `livres` (ainda sem categoria) e chama-lo de
    # antigo foi o que fez a tela dizer 3 e a frase dizer 2 (02/09/2026).
    # A conta sai daqui, e nao de um "-1" no JavaScript: quando o lancamento
    # aberto JA tem categoria ele nem esta na lista, e subtrair mentiria.
    atual = lanc['id'] if lanc else None
    antigos = sum(1 for a in livres if a['id'] != atual)
    return jsonify(
        ok=True, n=len(livres), livres=len(livres), antigos=antigos,
        ocupados=len(todos) - len(livres),
        saidas=saidas, entradas=len(livres) - saidas,
        exemplos=[{'descricao': ExtratoLancamento.corrigir_acento(a['descricao'])[:70],
                   'valor': float(a['valor']),
                   'data': a['data'].strftime('%d/%m/%Y') if a.get('data') else ''}
                  for a in livres[:6]])


@financeiro.route('/financeiro/extrato/lote', methods=['POST'])
@permission_required('financeiro.extrato')
def extrato_lote():
    """Classifica varios de uma vez — pelo MESMO assistente do de um.

    Ate 02/09/2026 o lote tinha um modal proprio, menor de proposito:
    categoria, centro e uma caixinha "criar regra junto". Na pratica virou
    uma segunda tela com regras diferentes das do assistente — sem escolher
    o trecho, sem condicoes, sem titulo. O Anderson pediu identico, e
    identico e a palavra certa: a tela do lote passou a ser o assistente,
    com os mesmos passos e o mesmo JS.

    O que o lote NAO pode espelhar, e por que:

    casar titulo  e 1 para 1 — um titulo existente casa com UM lancamento.
                  No lote so existem "criar para cada um" e "sem titulo";
    programacao   nasce UMA, do lancamento mais recente da selecao. Uma por
                  lancamento faria N contas mensais da mesma coisa.

    A ordem aqui e de proposito: cria a regra, classifica os SELECIONADOS e
    so entao retroage. Assim o retroativo pega exatamente os OUTROS — os
    selecionados ja tem categoria e o ``so_sem_categoria`` os pula — e o
    numero que aparece na frase e o certo, sem subtracao adivinhada.
    """
    from models.extrato_lancamento import ExtratoLancamento, RegraExtrato
    f = request.form
    ids = [int(i) for i in f.getlist('lanc') if str(i).isdigit()]
    if not ids:
        flash('Nenhum lançamento selecionado.', 'warning')
        return _volta_extrato()

    marks = ','.join(['%s'] * len(ids))
    lancs = execute_query(
        f'SELECT id, empresa_id, conta, valor, descricao, categoria_id, data, '
        f'       par_estado '
        f'  FROM extrato_lancamentos WHERE id IN ({marks}) ORDER BY data DESC',
        tuple(ids), fetch=True) or []

    # Duas exclusões, contadas SEPARADAMENTE porque dizem coisas diferentes:
    # "já tem categoria" é decisão tomada; "travado" é ponta de transferência
    # esperando o par. Somar os dois num "pulados" esconderia a transferência
    # justamente de quem precisa vê-la.
    from utils.extrato_par import ESTADOS_TRAVA
    ids_travados = {l['id'] for l in lancs
                    if (l.get('par_estado') or '') in ESTADOS_TRAVA}
    # Boleto pago pelo Bradesco ainda sem o favorecido: espera o nome (07/12/2026).
    ids_aguardando = {l['id'] for l in lancs
                      if l['id'] not in ids_travados and ExtratoLancamento.aguardando_nome(l)}
    if ids_aguardando:
        n = len(ids_aguardando)
        flash(f'{n} da seleção {"está" if n == 1 else "estão"} aguardando o Bradesco informar quem recebeu '
              f'o boleto e {"ficou" if n == 1 else "ficaram"} de fora: o nome chega amanhã.', 'warning')
    livres = [l for l in lancs
              if not l['categoria_id'] and l['id'] not in ids_travados and l['id'] not in ids_aguardando]
    pulados = len(lancs) - len(livres) - len(ids_travados) - len(ids_aguardando)
    if ids_travados:
        n = len(ids_travados)
        flash(f'{n} da seleção {"é" if n == 1 else "são"} ponta de '
              f'TRANSFERÊNCIA entre contas do grupo e {"ficou" if n == 1 else "ficaram"} '
              'de fora: transferência se resolve aprovando o par, não '
              'classificando um lado.', 'warning')
    if not livres:
        # Só fala de categoria se havia algum com categoria. Dizer "todos já
        # têm categoria" quando todos eram transferência seria mentir para
        # quem acabou de ler o aviso de cima.
        if pulados:
            flash('Todos os selecionados já têm categoria — o lote não '
                  'sobrescreve decisão já tomada.', 'warning')
        return _volta_extrato()

    # Credito e receita, debito e despesa: uma categoria nao serve aos dois.
    sinais = {('R' if float(l['valor']) >= 0 else 'P') for l in livres}
    if len(sinais) > 1:
        flash('A seleção mistura entradas e saídas — classifique cada '
              'sentido de uma vez, porque uma categoria não serve aos dois.',
              'danger')
        return _volta_extrato()

    cat_raw = (f.get('categoria_id') or '').strip()
    cat = next((c for c in FinCategoria.listar() if str(c['id']) == cat_raw), None)
    if not cat:
        flash('Escolha a categoria.', 'danger')
        return _volta_extrato()
    # A MESMA regra do de um lancamento, e nao uma parecida: TRANSFERENCIA
    # vale nos dois sentidos (e dinheiro seu andando de conta) e INVESTIMENTO
    # vale na saida. Escrever aqui uma versao mais curta fez o lote recusar as
    # 41 categorias de investimento que a propria tela oferecia (02/09/2026).
    esperado = next(iter(sinais))
    aceitos = {esperado, 'T'} | ({'I'} if esperado == 'P' else set())
    if cat['tipo'] not in aceitos:
        flash(('A seleção é de CRÉDITOS — escolha receita ou transferência.'
               if esperado == 'R' else
               'A seleção é de DÉBITOS — escolha despesa, investimento '
               'ou transferência.'), 'danger')
        return _volta_extrato()

    centro_raw = (f.get('centro_custo_id') or '').strip()
    centro = int(centro_raw) if centro_raw.isdigit() else None

    #: O REPRESENTANTE da selecao: o mais recente. E dele que saem o trecho
    #: proposto, o dia da programacao e o valor esperado — o mes que acabou de
    #: acontecer diz mais sobre o proximo do que um de seis meses atras.
    rep_raw = (f.get('rep_id') or '').strip()
    rep = next((l for l in livres if str(l['id']) == rep_raw), livres[0])

    # ---- A REGRA (uma so, para a selecao inteira) -----------------------
    virar_regra = f.get('memorizar') == 'on'
    retroagir = f.get('retroagir') == 'on'
    mem_id, varridos, aviso = None, 0, None

    if virar_regra:
        d = _regra_do_form(f, rep)
        if not d['termos'] or len(' '.join(d['termos'])) < 4:
            flash('A regra precisa de pelo menos um trecho com 4 letras.', 'danger')
            return _volta_extrato()
        if d['escopo'] == 'lista' and not d['empresas']:
            flash('Escolha ao menos uma empresa para a regra.', 'danger')
            return _volta_extrato()
        if d['escopo'] == 'grupo' and not d['grupo_id']:
            flash('Escolha o grupo de empresas.', 'danger')
            return _volta_extrato()

        mem_id = RegraExtrato.criar(
            d['termos'], cat['id'], centro,
            empresa_id=rep.get('empresa_id'),
            conta=d['conta'], sinal=d['sinal'], valor_exato=d['valor_exato'],
            escopo=d['escopo'], grupo_id=d['grupo_id'], empresas=d['empresas'],
            aplicar=d['aplicar'], criado_por=current_user.id)

        if mem_id:
            registrar('escrita.criou_regra_extrato', 'financeiro',
                      tabela='fin_extrato_memorizacoes', registro_id=mem_id,
                      depois={'termos': d['termos'], 'categoria': cat['nome'],
                              'centro_custo_id': centro, 'conta': d['conta'],
                              'sinal': d['sinal'], 'valor_exato': d['valor_exato'],
                              'escopo': d['escopo'], 'grupo_id': d['grupo_id'],
                              'empresas': sorted(d['empresas']),
                              'aplicar': d['aplicar'], 'retroagiu': retroagir,
                              'origem': 'lote', 'selecionados': len(livres)})
        else:
            aviso = ('Já existe uma regra ativa idêntica — com os mesmos '
                     'trechos, as mesmas condições e o mesmo alcance. Os '
                     'lançamentos foram classificados, mas nenhuma regra '
                     'nova nasceu.')

    # ---- CLASSIFICAR os selecionados ------------------------------------
    for l in livres:
        ExtratoLancamento.classificar(l['id'], cat['id'], centro, mem_id)
    if mem_id:
        RegraExtrato.contar_uso(mem_id, len(livres))

    # ---- RETROAGIR: agora pega exatamente os OUTROS ---------------------
    if mem_id and retroagir:
        varridos = RegraExtrato.aplicar_retroativa(mem_id)

    # ---- O TITULO, um por lancamento ------------------------------------
    # "casar" nao existe aqui: casar e 1 para 1. Sobram criar e nao.
    titulo_acao = (f.get('titulo_acao') or 'nao').strip()
    criados, falhou_titulo = 0, 0
    if titulo_acao == 'criar' and cat['tipo'] != 'T':
        for l in livres:
            leitura = ExtratoLancamento.ler_descricao(l['descricao'])
            okc, motivo, tid = ExtratoLancamento.conciliar(
                l, criar={'competencia': l['data'].replace(day=1),
                          'contraparte_nome': leitura['nome'] or cat['nome'],
                          'contraparte_doc': leitura['doc'],
                          'categoria_id': cat['id'],
                          'centro_custo_id': centro},
                usuario_id=current_user.id)
            if okc:
                criados += 1
                registrar('escrita.conciliou_extrato', 'financeiro',
                          tabela='fin_titulos', registro_id=tid,
                          depois={'lancamento_id': l['id'], 'acao': 'criar',
                                  'valor': float(l['valor']), 'origem': 'lote'})
            else:
                falhou_titulo += 1

    # ---- "ISSO SE REPETE?" — UMA programacao, do representante ----------
    repete = (f.get('repete') or '').strip()
    prog_msg = ''
    if criados and repete in ('fixa', 'variavel') and virar_regra:
        from datetime import date as _date
        leitura = ExtratoLancamento.ler_descricao(rep['descricao'])
        nome_prog = (leitura['nome'] or cat['nome'])[:255]
        tipo_prog = 'R' if rep['valor'] >= 0 else 'P'
        dup = execute_query(
            'SELECT id FROM fin_programacoes '
            ' WHERE ativo = 1 AND empresa_id = %s AND tipo = %s '
            '   AND contraparte_nome = %s',
            (rep.get('empresa_id'), tipo_prog, nome_prog),
            fetch=True, fetch_one=True)
        if dup:
            # Aviso, não alerta: nada falhou. A programação que existe é a
            # que vale, e criar outra faria o gerar_mes duplicar a conta.
            flash(f'Já existe programação ativa para "{nome_prog}" — '
                  'a que existe continua valendo.', 'info')
        else:
            dt = rep['data']
            inicio = (_date(dt.year + 1, 1, 1) if dt.month == 12
                      else _date(dt.year, dt.month + 1, 1))
            pid = FinProgramacao.criar(
                empresa_id=rep.get('empresa_id'), tipo=tipo_prog,
                descricao=nome_prog, contraparte_nome=nome_prog,
                categoria_id=cat['id'],
                valor_esperado=abs(float(rep['valor'])),
                dia_vencimento=dt.day,
                variavel=(repete == 'variavel'), inicio=inicio,
                contraparte_doc=leitura['doc'] or None,
                centro_custo_id=centro)
            if pid and pid is not True:
                registrar('escrita.criou_programacao', 'financeiro',
                          tabela='fin_programacoes', registro_id=pid,
                          depois={'contraparte': nome_prog,
                                  'valor_esperado': abs(float(rep['valor'])),
                                  'dia_vencimento': dt.day,
                                  'variavel': repete == 'variavel',
                                  'inicio': str(inicio), 'origem': 'lote'})
                prog_msg = (f'Programação criada: todo dia {dt.day}'
                            + (', valor variável.' if repete == 'variavel'
                               else f', {abs(float(rep["valor"])):.2f} esperados.'))

    registrar('escrita.classificou_extrato_lote', 'financeiro',
              tabela='extrato_lancamentos',
              depois={'quantos': len(livres), 'ids': [l['id'] for l in livres],
                      'categoria': cat['nome'], 'centro_custo_id': centro,
                      'regra_id': mem_id, 'titulos_criados': criados,
                      'retroagiu': bool(mem_id and retroagir),
                      'antigos': varridos,
                      'pulados_ja_classificados': pulados})

    # ---- A FRASE, na mesma forma do assistente de um --------------------
    aprovar = f.get('aplicar') == 'aprovar'
    partes = []
    if varridos and not aprovar:
        partes.append(
            '%d lançamentos classificados em "%s" — os %d que você marcou e '
            'mais %s.' % (len(livres) + varridos, cat['nome'], len(livres),
                          'um que já estava no extrato' if varridos == 1
                          else '%d que já estavam no extrato' % varridos))
    else:
        partes.append('%d lançamento%s classificado%s em "%s".'
                      % (len(livres), '' if len(livres) == 1 else 's',
                         '' if len(livres) == 1 else 's', cat['nome']))
        if varridos:
            partes.append('Mais %s preenchido%s e marcado%s "a conferir".'
                          % ('um antigo foi' if varridos == 1
                             else '%d antigos foram' % varridos,
                             '' if varridos == 1 else 's',
                             '' if varridos == 1 else 's'))
    if criados:
        partes.append('%d título%s criado%s já quitado%s.'
                      % (criados, '' if criados == 1 else 's',
                         '' if criados == 1 else 's',
                         '' if criados == 1 else 's'))
    if falhou_titulo:
        partes.append('%d não deu para conciliar.' % falhou_titulo)
    if prog_msg:
        partes.append(prog_msg)
    if mem_id:
        partes.append('Regra criada: os próximos %s.'
                      % ('vão pedir sua conferência' if aprovar
                         else 'entram sozinhos'))
        if retroagir and not varridos:
            partes.append('Nenhum lançamento antigo se encaixou.')
    if pulados:
        partes.append('%d já tinha%s categoria e ficou como estava%s.'
                      % (pulados, '' if pulados == 1 else 'm',
                         '' if pulados == 1 else 'm'))
    flash(' '.join(partes), 'success')
    if aviso:
        flash(aviso, 'warning')
    return _volta_extrato()

@financeiro.route('/financeiro/extrato/lote/titulos', methods=['POST'])
@permission_required('financeiro.extrato')
def extrato_lote_titulos():
    """Gera (ou casa) os titulos dos lancamentos JA CLASSIFICADOS.

    E o que faz o classificado-por-regra aparecer no DRE: regra nao cria
    titulo, e o DRE le titulos. A competencia de cada um e o mes do proprio
    lancamento.
    """
    from models.extrato_lancamento import ExtratoLancamento
    ids = [int(i) for i in request.form.getlist('lanc') if str(i).isdigit()]
    if not ids:
        flash('Nenhum lançamento selecionado.', 'warning')
        return _volta_extrato()

    marks = ','.join(['%s'] * len(ids))
    lancs = execute_query(
        f"""SELECT e.*, c.tipo AS cat_tipo, c.nome AS cat_nome
              FROM extrato_lancamentos e
              JOIN fin_categorias c ON c.id = e.categoria_id
             WHERE e.id IN ({marks})""", tuple(ids), fetch=True) or []

    criados, casados, pulados, erros = 0, 0, 0, []
    for l in lancs:
        if l['cat_tipo'] == 'T':
            pulados += 1              # transferencia nao e obrigacao
            continue
        ja = execute_query(
            'SELECT 1 FROM fin_titulo_baixas WHERE lancamento_id = %s '
            'UNION SELECT 1 FROM fin_titulos WHERE chave_idem = %s LIMIT 1',
            (l['id'], 'extrato:%s' % l['id']), fetch=True, fetch_one=True)
        if ja:
            pulados += 1              # ja amarrado: idempotente
            continue

        # CASA-PRIMEIRO: se uma programacao ja gerou o titulo do mes, a baixa
        # entra nele — criar outro duplicaria a conta no DRE.
        leitura = ExtratoLancamento.ler_descricao(l['descricao'])
        alvo = None
        for cand in ExtratoLancamento.titulos_candidatos(l, limite=3):
            saldo = float(cand['valor']) - float(cand['valor_baixado'] or 0)
            if (leitura['doc'] and cand['contraparte_doc'] == leitura['doc']
                    and abs(saldo - abs(float(l['valor']))) <= 0.01):
                alvo = cand['id']
                break

        if alvo:
            ok, motivo, tid = ExtratoLancamento.conciliar(
                l, titulo_id=alvo, usuario_id=current_user.id)
            if ok:
                casados += 1
            else:
                erros.append('#%s: %s' % (l['id'], motivo))
            continue

        ok, motivo, tid = ExtratoLancamento.conciliar(
            l, criar={'competencia': l['data'].replace(day=1),
                      'contraparte_nome': leitura['nome'] or l['cat_nome'],
                      'contraparte_doc': leitura['doc'],
                      'categoria_id': l['categoria_id'],
                      'centro_custo_id': l['centro_custo_id']},
            usuario_id=current_user.id)
        if ok:
            criados += 1
        else:
            erros.append('#%s: %s' % (l['id'], motivo))

    registrar('escrita.gerou_titulos_lote', 'financeiro',
              tabela='fin_titulos',
              depois={'ids': ids, 'criados': criados, 'casados': casados,
                      'pulados': pulados, 'erros': erros[:5]})

    partes = []
    if criados:
        partes.append(f'{criados} título(s) criados já quitados')
    if casados:
        partes.append(f'{casados} casado(s) com título existente')
    if pulados:
        partes.append(f'{pulados} pulado(s) — transferência ou já amarrado')
    if erros:
        partes.append(f'{len(erros)} com erro: {"; ".join(erros[:3])}')
    flash(('. '.join(partes) + '. O DRE já reflete.') if (criados or casados)
          else ('. '.join(partes) or 'Nada a fazer.'),
          'success' if (criados or casados) else 'warning')
    return _volta_extrato(classif='sim')


# =======================================================================
# TRANSFERÊNCIAS ENTRE CONTAS DO GRUPO (11/09/2026)
#
# A fila que o Anderson pediu: "saiu do EFI 5.000 e no Sicredi entrou 5.000,
# aí já era para aparecer para aprovar, porque é óbvio a transferência".
#
# A tela lê o ESTADO GRAVADO (par_estado), não o detector. O detector roda na
# importação; aqui mostramos o que está travado de verdade. Reexecutá-lo a
# cada abertura varreria 4.387 linhas para mostrar coisa que ninguém marcou.
# =======================================================================
def _cats_por_grupo(cats, tipos):
    """[(grupo, [{'id','rotulo'}])] para <optgroup>: sub aparece como 'Pai · Sub'
    (o plano tem 4 'Energia' e 3 'Internet' sem o pai — indistinguíveis)."""
    nome = {c['id']: c['nome'] for c in cats}
    grupos = {}
    for c in cats:
        if c['tipo'] not in tipos:
            continue
        rot = (f"{nome.get(c['pai_id'])} · {c['nome']}" if c.get('pai_id') else c['nome'])
        if c['tipo'] == 'T':
            rot += ' (fora do DRE)'
        grupos.setdefault(c['grupo'], []).append({'id': c['id'], 'rotulo': rot})
    return list(grupos.items())


def _volta_transferencias():
    return redirect(url_for('financeiro.extrato_transferencias'))


@financeiro.route('/financeiro/extrato/transferencias')
@permission_required('financeiro.extrato')
def extrato_transferencias():
    from utils.extrato_par import (empresas_do_grupo, _marcas, _nomeia_grupo,
                                   categoria_entre_contas, sugestao_por_lado)
    travados = execute_query(
        """SELECT id, empresa_id, banco, conta, data, valor, descricao,
                  par_id, par_estado
             FROM extrato_lancamentos
            WHERE par_estado IN ('casado', 'suspeito')
            ORDER BY data DESC, id DESC""", fetch=True) or []
    por_id = {l['id']: l for l in travados}

    # UM cartão por par, não dois: a saída lidera (é de onde o dinheiro saiu)
    # e a entrada vem dentro dele. Mostrar os dois lados como linhas soltas
    # seria repetir o defeito que a tela existe para consertar.
    pares, vistos, _sug = [], set(), {}
    for l in travados:
        if l['par_estado'] != 'casado' or l['id'] in vistos:
            continue
        outro = por_id.get(l['par_id'])
        if not outro:
            continue                      # par fora da lista: cai em suspeito
        saiu, entrou = ((l, outro) if float(l['valor']) < 0 else (outro, l))
        vistos.add(l['id'])
        vistos.add(outro['id'])
        par = {
            'saiu': saiu, 'entrou': entrou,
            'valor': abs(float(saiu['valor'])),
            'dias': (entrou['data'] - saiu['data']).days,
            'mesma_empresa': saiu['empresa_id'] == entrou['empresa_id'],
        }
        if not par['mesma_empresa']:
            # Par ENTRE empresas: uma categoria por lado, pré-marcada pela regra
            # memorizada (ou pró-labore, se PJ -> PF). Aprovar continua manual.
            # Uma sugestão por CAMINHO (de -> para), não por par: 68 pares x 5
            # consultas deixaram a tela em minutos (14/09/2026).
            caminho = (saiu['empresa_id'], entrou['empresa_id'])
            if caminho not in _sug:
                _sug[caminho] = sugestao_por_lado(*caminho)
            par['sug_saida'], par['sug_entrada'], par['de_regra'] = _sug[caminho]
        pares.append(par)

    # Para o suspeito, PARA QUEM ele aponta não está em coluna nenhuma — é
    # lido da descrição na hora. São poucos e é comparação de texto em
    # memória; guardar a resposta criaria um dado que envelhece quando o
    # cadastro do grupo muda.
    grupo = empresas_do_grupo()
    marcas = _marcas(grupo)
    apelido = {e['cliente_id']: (e['apelido'] or e['nome']) for e in grupo}
    suspeitos = []
    for l in travados:
        if l['par_estado'] != 'suspeito':
            continue
        cid, txt = _nomeia_grupo(l['descricao'], marcas)
        suspeitos.append({
            'l': l, 'marca': txt,
            'aponta': apelido.get(cid, '—'),
            'propria': cid == l['empresa_id'],
        })
    suspeitos.sort(key=lambda s: (s['aponta'], -abs(float(s['l']['valor']))))

    # agrupado por destino: é assim que ele vai liberar em lote (os 124 dele
    # de uma vez, os 13 da Brilho de outra)
    destinos = {}
    for s in suspeitos:
        d = destinos.setdefault(s['aponta'], {'itens': [], 'total': 0.0})
        d['itens'].append(s)
        d['total'] += abs(float(s['l']['valor']))

    _emps, _sel, mapa = _empresas_ctx()

    # O que já chegou de extrato de cada destino: sem isto a lista "esperando
    # o extrato de X" não diz se falta um mês da conta conhecida ou se o
    # dinheiro caiu numa conta que ninguém cadastrou (14/09/2026).
    from datetime import date as _date
    from models.extrato_lancamento import FinContaBancaria, ExtratoLancamento
    _rot = ['Jan', 'Fev', 'Mar', 'Abr', 'Mai', 'Jun', 'Jul', 'Ago', 'Set', 'Out', 'Nov', 'Dez']
    from utils.extrato_ingest import banco_curto as _bc
    def banco_curto_safe(b):
        try:
            return _bc(None, b)
        except Exception:
            return b or 'banco'
    cobertura_dest = {}
    try:
        _cob = FinContaBancaria.cobertura(_date.today().year)
        _cid_por_apelido = {v: k for k, v in apelido.items()}
        for ap in destinos:
            cid = _cid_por_apelido.get(ap)
            linhas = []
            for c in _cob:
                if c['empresa_id'] != cid:
                    continue
                ms = sorted(c['meses'])
                faixa = (f"{_rot[ms[0]-1]}–{_rot[ms[-1]-1]}" if len(ms) > 1 else (_rot[ms[0]-1] if ms else 'nada'))
                faltam = [_rot[m-1] for m in range(ms[0], ms[-1] + 1) if m not in c['meses']] if ms else []
                linhas.append({'banco': c['banco'], 'conta': c['conta'], 'faixa': faixa,
                               'faltam': faltam, 'cadastrada': c['cadastrada'], 'total': c['total']})
            # pista: "TRANSF CC PARA CC" e afins são transferência DENTRO do
            # mesmo banco — o destino tem conta naquele banco, ainda sem extrato
            pistas = {}
            for it in destinos[ap]['itens']:
                d = (it['l'].get('descricao') or '').upper()
                if 'CC PARA CC' in d or 'CC PARA CP' in d or 'TRANSF CC' in d or 'TRANSFERENCIA ENTRE CONTAS' in d:
                    b = banco_curto_safe(it['l'].get('banco'))
                    pistas[b] = pistas.get(b, 0) + 1
            cobertura_dest[ap] = linhas
            if pistas:
                cobertura_dest[ap + '::pistas'] = pistas
    except Exception:
        logging.getLogger(__name__).exception('[transferencias] cobertura dos destinos falhou (segue sem)')

    registrar('leitura.transferencias', 'financeiro')
    return render_template(
        'financeiro/extrato_transferencias.html',
        pares=pares, destinos=destinos, cobertura_dest=cobertura_dest,
        total_pares=sum(p['valor'] for p in pares),
        total_suspeitos=sum(abs(float(s['l']['valor'])) for s in suspeitos),
        n_suspeitos=len(suspeitos), mapa=mapa,
        # nome e logo do banco pelo CADASTRO (o extrato guarda '0237')
        conta_de=ExtratoLancamento.conta_resolver(),
        COR_BANCO=_cores_banco(),
        categorias=FinCategoria.listar(),
        cats_saida=_cats_por_grupo(FinCategoria.listar(), ('P', 'I', 'T')),
        cats_entrada=_cats_por_grupo(FinCategoria.listar(), ('R', 'T')),
        cat_entre_contas=categoria_entre_contas())


@financeiro.route('/financeiro/extrato/transferencias/aprovar', methods=['POST'])
@permission_required('financeiro.extrato')
def extrato_transferencias_aprovar():
    """Aprova um par ou vários — a decisão é a mesma para todos: é dinheiro seu
    andando de conta, e vai para 'Entre contas do grupo' nos dois lados."""
    from utils.extrato_par import aprovar
    ids = [int(i) for i in request.form.getlist('lanc') if str(i).isdigit()]
    if not ids:
        flash('Nenhum par selecionado.', 'warning')
        return _volta_transferencias()
    ok, nao = aprovar(ids, usuario_id=current_user.id)
    registrar('escrita.aprovou_transferencia', 'financeiro',
              tabela='extrato_lancamentos',
              depois={'pares': [list(p) for p in ok],
                      'recusados': [list(map(str, r)) for r in nao[:5]]})
    if ok:
        flash(f'{len(ok)} transferência(s) aprovada(s) — os dois lados foram '
              'classificados como "Entre contas do grupo" e ficam fora do DRE.',
              'success')
    for _lid, motivo in nao[:3]:
        flash(f'Não aprovei: {motivo}', 'warning')
    return _volta_transferencias()


@financeiro.route('/financeiro/extrato/transferencias/aprovar-lado', methods=['POST'])
@permission_required('financeiro.extrato')
def extrato_transferencias_aprovar_lado():
    """Par ENTRE empresas: aprova com uma categoria por lado (pró-labore na
    Qualicontax = despesa; no Anderson PF = receita). Cada lado vira título
    quitado e aparece no DRE da sua empresa. Opcionalmente memoriza a regra
    do par de empresas para os próximos virem pré-marcados."""
    from utils.extrato_par import aprovar_por_lado, guardar_regra_par
    from models.extrato_lancamento import ExtratoLancamento
    f = request.form
    ids = [int(i) for i in f.getlist('lanc') if str(i).isdigit()]
    if not ids:
        flash('Nenhum par selecionado.', 'warning')
        return _volta_transferencias()
    itens = []
    for lid in ids:
        cs = (f.get(f'saida_{lid}') or '').strip()
        ce = (f.get(f'entrada_{lid}') or '').strip()
        if not (cs.isdigit() and ce.isdigit()):
            flash(f'Par #{lid}: escolha a categoria dos dois lados.', 'danger')
            return _volta_transferencias()
        itens.append((lid, int(cs), int(ce)))
    ok, nao = aprovar_por_lado(itens, usuario_id=current_user.id)
    regras = 0
    if f.get('memorizar') == 'on':
        cats = {lid: (cs, ce) for lid, cs, ce in itens}
        for saiu_id, entrou_id in ok:
            a, b = ExtratoLancamento.get(saiu_id), ExtratoLancamento.get(entrou_id)
            par_cats = cats.get(saiu_id) or cats.get(entrou_id)
            if a and b and par_cats:
                guardar_regra_par(a['empresa_id'], b['empresa_id'], *par_cats)
                regras += 1
    registrar('escrita.aprovou_transferencia_por_lado', 'financeiro',
              tabela='extrato_lancamentos',
              depois={'pares': [list(p) for p in ok], 'itens': [list(i) for i in itens],
                      'regras': regras, 'recusados': [list(map(str, r)) for r in nao[:5]]})
    if ok:
        flash(f'{len(ok)} par(es) aprovado(s) com uma categoria por lado — cada '
              'lado virou título quitado e já aparece no DRE da sua empresa.'
              + (' Regra memorizada: os próximos pares desse caminho vêm pré-marcados.' if regras else ''),
              'success')
    for _lid, motivo in nao[:3]:
        flash(f'Não aprovei: {motivo}', 'warning')
    return _volta_transferencias()


@financeiro.route('/financeiro/extrato/transferencias/liberar', methods=['POST'])
@permission_required('financeiro.extrato')
def extrato_transferencias_liberar():
    """Libera sem a outra ponta, classificando no mesmo gesto."""
    from utils.extrato_par import liberar
    f = request.form
    ids = [int(i) for i in f.getlist('lanc') if str(i).isdigit()]
    motivo = (f.get('motivo') or '').strip()
    cat_raw = (f.get('categoria_id') or '').strip()
    cat = next((c for c in FinCategoria.listar() if str(c['id']) == cat_raw), None)
    if not ids:
        flash('Nenhum lançamento selecionado.', 'warning')
        return _volta_transferencias()
    if not motivo:
        flash('O motivo é obrigatório — é ele que explica, depois, por que '
              'aquele valor deixou de esperar a outra ponta.', 'danger')
        return _volta_transferencias()
    if not cat:
        flash('Escolha a categoria: liberar é decidir o que aquilo era.', 'danger')
        return _volta_transferencias()

    # Mesma regra do lote: uma categoria não serve a entrada e saída juntas.
    marks = ','.join(['%s'] * len(ids))
    sinais = execute_query(
        f'SELECT DISTINCT valor >= 0 AS credito FROM extrato_lancamentos '
        f' WHERE id IN ({marks})', tuple(ids), fetch=True) or []
    if len(sinais) > 1:
        flash('A seleção mistura entradas e saídas — libere um sentido de cada '
              'vez, porque uma categoria não serve aos dois.', 'danger')
        return _volta_transferencias()
    credito = bool(sinais and sinais[0]['credito'])
    aceitos = {'R', 'T'} if credito else {'P', 'T', 'I'}
    if cat['tipo'] not in aceitos:
        flash(('Estes são CRÉDITOS — escolha receita ou transferência.'
               if credito else
               'Estes são DÉBITOS — escolha despesa, investimento ou '
               'transferência.'), 'danger')
        return _volta_transferencias()

    ok, nao = liberar(ids, motivo, cat['id'], usuario_id=current_user.id)
    registrar('escrita.liberou_transferencia', 'financeiro',
              tabela='extrato_lancamentos',
              depois={'ids': ok, 'motivo': motivo, 'categoria_id': cat['id'],
                      'recusados': [list(map(str, r)) for r in nao[:5]]})
    if ok:
        flash(f'{len(ok)} lançamento(s) liberado(s) como "{cat["nome"]}". O '
              'motivo ficou gravado na linha e na auditoria.', 'success')
    for _lid, motivo_erro in nao[:3]:
        flash(f'Não liberei: {motivo_erro}', 'warning')
    return _volta_transferencias()


@financeiro.route('/financeiro/extrato/transferencias/negar', methods=['POST'])
@permission_required('financeiro.extrato')
def extrato_transferencias_negar():
    """"Não é transferência" — desfaz o par e devolve os dois lados à fila."""
    from utils.extrato_par import negar
    ids = [int(i) for i in request.form.getlist('lanc') if str(i).isdigit()]
    if not ids:
        flash('Nenhum selecionado.', 'warning')
        return _volta_transferencias()
    ok, nao = negar(ids, usuario_id=current_user.id)
    registrar('escrita.negou_transferencia', 'financeiro',
              tabela='extrato_lancamentos',
              depois={'ids': ok, 'recusados': [list(map(str, r)) for r in nao[:5]]})
    if ok:
        flash(f'{len(ok)} lançamento(s) destravado(s) — voltaram para a fila '
              'normal e podem ser classificados como qualquer outro.', 'success')
    for _lid, motivo in nao[:3]:
        flash(f'Não destravei: {motivo}', 'warning')
    return _volta_transferencias()


@financeiro.route('/financeiro/extrato/memorizacoes')
@permission_required('financeiro.extrato')
def extrato_memorizacoes():
    from models.extrato_lancamento import ExtratoLancamento, RegraExtrato
    regras = RegraExtrato.listar()
    _emps, _sel, mapa = _empresas_ctx()

    # Duas contagens por regra, e elas contam historias diferentes:
    #   presos    o que ELA classificou — e o que volta se for desfeita
    #   pendentes o que casa e AINDA nao entrou — o que o botao de retroagir
    #             vai pegar, escrito no proprio botao
    presos, pendentes, regra_empresas = {}, {}, {}
    universo = RegraExtrato.universo(so_sem_categoria=False) if regras else []
    for r in regras:
        presos[r['id']] = sum(1 for l in universo
                              if l.get('memorizacao_id') == r['id'])
        pendentes[r['id']] = len(RegraExtrato.preve(
            r, so_sem_categoria=True, universo=universo))
        if r.get('escopo') == 'lista':
            regra_empresas[r['id']] = [
                mapa.get(e) or ('empresa %s' % e)
                for e in sorted(RegraExtrato.empresas_da(r) or [])]

    return render_template('financeiro/extrato_memorizacoes.html',
                           memorizacoes=regras,
                           presos=presos, pendentes=pendentes,
                           regra_empresas=regra_empresas,
                           emp_mapa=mapa,
                           categorias=FinCategoria.listar(),
                           contas_cad=ExtratoLancamento.contas_mapa())


@financeiro.route('/financeiro/extrato/regra/<int:mem_id>/editar',
                  methods=['POST'])
@permission_required('financeiro.extrato')
def extrato_regra_editar(mem_id):
    """Edita a regra. Os ja classificados vao pelo caminho que o USUARIO
    escolher: ficam como estao, ou a regra nova decide de novo cada um."""
    from models.extrato_lancamento import RegraExtrato
    f = request.form
    volta = redirect(url_for('financeiro.extrato_memorizacoes'))
    r = RegraExtrato.get(mem_id)
    if not r or not r.get('ativo'):
        flash('Regra não encontrada (ou desativada).', 'danger')
        return volta

    termos = [t.strip() for t in f.getlist('termo') if t and t.strip()]
    cat_raw = (f.get('categoria_id') or '').strip()
    cats = FinCategoria.listar()
    cat = next((c for c in cats if str(c['id']) == cat_raw), None)
    if not termos or not cat:
        flash('A regra precisa de ao menos um trecho e uma categoria.', 'danger')
        return volta
    # trocar P por R viraria o sentido da regra — isso e criar OUTRA regra
    velha = next((c for c in cats if c['id'] == r.get('categoria_id')), None)
    if velha and cat['tipo'] != velha['tipo']:
        flash('A nova categoria é de outro tipo (entrada × saída) — '
              'para virar o sentido, crie outra regra.', 'danger')
        return volta

    conta = (f.get('conta') or '').strip()[:60] or None
    aplicar = (f.get('aplicar') or '').strip()
    presos = execute_query(
        'SELECT COUNT(*) n FROM extrato_lancamentos WHERE memorizacao_id = %s',
        (mem_id,), fetch=True, fetch_one=True)['n']
    antigos = (f.get('antigos') or '').strip()
    if presos and antigos not in ('ficam', 'reprocessa'):
        flash(f'Escolha o que fazer com os {presos} que a regra já '
              'classificou.', 'danger')
        return volta

    antes = {'termos': r.get('termos'), 'conta': r.get('conta'),
             'aplicar': r.get('aplicar'), 'categoria_id': r.get('categoria_id')}
    ok, motivo, _ = RegraExtrato.editar(
        mem_id, termos=termos, categoria_id=cat['id'], conta=conta,
        aplicar=aplicar or None)
    if not ok:
        flash(f'Não deu para editar: {motivo}', 'danger')
        return volta

    devolvidos = reclassificados = 0
    if presos and antigos == 'reprocessa':
        devolvidos, reclassificados = RegraExtrato.reprocessar(mem_id)

    registrar('escrita.editou_regra_extrato', 'financeiro',
              tabela='fin_extrato_memorizacoes', registro_id=mem_id,
              antes=antes,
              depois={'termos': termos, 'conta': conta, 'aplicar': aplicar,
                      'categoria_id': cat['id'],
                      'antigos': antigos or 'nada-preso',
                      'devolvidos': devolvidos,
                      'reclassificados': reclassificados})

    msg = 'Regra atualizada.'
    if antigos == 'reprocessa':
        msg += (f' {devolvidos} devolvido(s), {reclassificados} '
                'reclassificado(s) pela regra nova')
        if devolvidos > reclassificados:
            msg += (f' — {devolvidos - reclassificados} não casam mais e '
                    'voltaram para Sem categoria')
        msg += '.'
    elif presos:
        msg += f' Os {presos} já classificados ficaram como estavam.'
    flash(msg, 'success')
    return volta


@financeiro.route('/financeiro/extrato/memorizacoes/<int:mem_id>/retroagir',
                  methods=['POST'])
@permission_required('financeiro.extrato')
def extrato_regra_retroagir(mem_id):
    """Aplica a regra nos lancamentos antigos que ainda estao sem categoria.

    Existe porque criar a regra "so daqui para frente" e o caminho seguro, e
    depois a pessoa quer os antigos tambem. Sem este botao ela teria de
    apagar a regra e refazer.
    """
    from models.extrato_lancamento import RegraExtrato
    r = RegraExtrato.get(mem_id)
    if not r:
        flash('Regra não encontrada.', 'danger')
        return redirect(url_for('financeiro.extrato_memorizacoes'))
    if not r['ativo']:
        flash('Regra desativada — reative antes de aplicar nos antigos.', 'warning')
        return redirect(url_for('financeiro.extrato_memorizacoes'))

    n = RegraExtrato.aplicar_retroativa(mem_id)
    registrar('escrita.aplicou_regra_retroativa', 'financeiro',
              tabela='fin_extrato_memorizacoes', registro_id=mem_id,
              depois={'lancamentos_classificados': n,
                      'termos': r['termos'], 'aplicar': r['aplicar']})
    if n:
        flash(f'{n} lançamento(s) antigo(s) classificado(s)' +
              (' e marcados para conferência.' if r['aplicar'] == 'aprovar' else '.'),
              'success')
    else:
        flash('Nenhum lançamento antigo se encaixou nesta regra.', 'warning')
    return redirect(url_for('financeiro.extrato_memorizacoes'))


@financeiro.route('/financeiro/extrato/memorizacoes/<int:mem_id>/alternar',
                  methods=['POST'])
@permission_required('financeiro.extrato')
def extrato_memorizacao_alternar(mem_id):
    from models.extrato_lancamento import ExtratoMemorizacao
    m = ExtratoMemorizacao.get(mem_id)
    if not m:
        flash('Memorização não encontrada.', 'danger')
    else:
        ligar = not m['ativo']
        # Ao DESLIGAR, a pessoa escolhe o que acontece com o passado. Ao
        # religar nao ha o que perguntar: a regra volta a valer para o que
        # vier, e o retroativo e um gesto proprio.
        devolver = (not ligar) and request.form.get('devolver') == 'on'
        if ligar:
            ExtratoMemorizacao.set_ativa(mem_id, True)
            devolvidos = 0
        else:
            devolvidos = ExtratoMemorizacao.desativar(mem_id, devolver=devolver)
        registrar('escrita.alternou_regra_extrato', 'financeiro',
                  tabela='fin_extrato_memorizacoes', registro_id=mem_id,
                  antes={'ativo': bool(m['ativo'])},
                  depois={'ativo': ligar, 'devolveu': devolver,
                          'lancamentos_devolvidos': devolvidos})
        if ligar:
            flash('Regra reativada — ela volta a valer para o que vier.', 'success')
        elif devolver:
            flash(f'Regra desativada e {devolvidos} lançamento(s) voltaram para '
                  '"sem categoria". O que foi classificado à mão não foi tocado.',
                  'success')
        else:
            flash('Regra desativada — ela para de valer daqui para frente, e o '
                  'que já classificou continua como está.', 'success')
    return redirect(url_for('financeiro.extrato_memorizacoes'))


# =======================================================================
# Destaques da HOME do Financeiro — mesmo padrão da home do Fiscal:
# a página abre instantânea e busca isto por fetch (home_destaques.js);
# cache de 60s; card que falhar é OMITIDO (melhor faltar que mentir).
# =======================================================================
import threading
import time as _time
from datetime import datetime as _dt, timezone as _tz

_FIN_HOME_CACHE: dict = {}
_FIN_HOME_LOCK = threading.Lock()
_FIN_HOME_TTL_S = 60


def _fin_brl(v):
    s = f'{float(v or 0):,.2f}'
    return 'R$ ' + s.replace(',', 'X').replace('.', ',').replace('X', '.')


def _fin_home_payload():
    from models.fin_titulo import FinTitulo, FinCategoria, FinFluxo
    from utils.db_helper import execute_query
    import logging
    log = logging.getLogger(__name__)
    cards, counters = [], {}

    def card(fn):
        try:
            c = fn()
            if c:
                cards.append(c)
        except Exception:
            log.exception('[fin-home] card falhou')

    resumo = None
    try:
        resumo = FinTitulo.resumo()
    except Exception:
        log.exception('[fin-home] resumo falhou')

    def _c_receber():
        if resumo is None:
            return None
        r = resumo['R']
        return {'icone': 'fa-hand-holding-dollar', 'titulo': 'A receber (R$)',
                'valor': int(round(float(r['em_aberto'] or 0))),
                'apoio': f"{r['qtd'] or 0} título(s) em aberto · "
                         f"{_fin_brl(r['vencido'])} vencidos",
                'trend': {'tipo': 'neutro', 'rotulo': 'aberto'}}

    def _c_pagar():
        if resumo is None:
            return None
        p = resumo['P']
        return {'icone': 'fa-money-bill-transfer', 'titulo': 'A pagar (R$)',
                'valor': int(round(float(p['em_aberto'] or 0))),
                'apoio': f"{p['qtd'] or 0} título(s) em aberto · "
                         f"{_fin_brl(p['vencido'])} vencidos",
                'trend': {'tipo': 'neutro', 'rotulo': 'aberto'}}

    def _c_saldo():
        sd = FinFluxo.saldo_vigente()
        if not sd:
            return None                      # sem saldo, sem card — não inventa
        return {'icone': 'fa-vault', 'titulo': 'Saldo real (R$)',
                'valor': int(round(float(sd['valor'] or 0))),
                'apoio': ('informado ' + ('à mão' if sd['origem'] == 'manual'
                          else 'pelo extrato') +
                          f" em {sd['data'].strftime('%d/%m')}"),
                'trend': {'tipo': 'neutro', 'rotulo': 'caixa'}}

    def _c_extrato():
        row = execute_query(
            """SELECT COUNT(*) AS n FROM extrato_lancamentos
                WHERE data >= CURDATE() - INTERVAL 30 DAY""",
            fetch=True, fetch_one=True) or {}
        dias = execute_query(
            """SELECT data, COUNT(*) AS n FROM extrato_lancamentos
                WHERE data >= CURDATE() - INTERVAL 13 DAY
                GROUP BY data""", fetch=True) or []
        mapa = {r['data'].isoformat(): int(r['n']) for r in dias}
        serie = []
        for i in range(13, -1, -1):
            d = (date.today() - __import__('datetime').timedelta(days=i)).isoformat()
            serie.append(mapa.get(d, 0))
        c = {'icone': 'fa-university', 'titulo': 'Extrato: 30 dias',
             'valor': int(row.get('n') or 0),
             'apoio': 'lançamentos importados do banco',
             'trend': {'tipo': 'neutro', 'rotulo': '30d'}}
        if any(serie):                       # sparkline só com série real
            c['spark'] = serie
            c['spark_tipo'] = 'barra'
        return c

    def _c_resultado():
        row = execute_query(
            """SELECT COUNT(*) AS n,
                      COALESCE(SUM(CASE WHEN c.tipo = 'R' THEN t.valor
                                        ELSE -t.valor END), 0) AS res
                 FROM fin_titulos t
                 JOIN fin_categorias c ON c.id = t.categoria_id
                WHERE t.status <> 'cancelado'
                  AND t.competencia >= (CURDATE() - INTERVAL (DAY(CURDATE())-1) DAY)""",
            fetch=True, fetch_one=True) or {}
        if not row.get('n'):
            return None                      # mês sem lançamento não vira card
        return {'icone': 'fa-chart-pie', 'titulo': 'Resultado do mês (R$)',
                'valor': int(round(float(row.get('res') or 0))),
                'apoio': f"competência {date.today().strftime('%m/%Y')} · "
                         f"{row['n']} título(s) — ver DRE",
                'trend': {'tipo': 'neutro', 'rotulo': 'competência'}}

    card(_c_receber)
    card(_c_pagar)
    card(_c_saldo)
    card(_c_extrato)
    card(_c_resultado)

    def conta(chave, sql):
        try:
            r = execute_query(sql, fetch=True, fetch_one=True) or {}
            counters[chave] = int(r.get('n') or 0)
        except Exception:
            log.exception('[fin-home] contador %s falhou', chave)

    conta('titulos', "SELECT COUNT(*) n FROM fin_titulos WHERE status IN ('aberto','parcial')")
    conta('extrato', 'SELECT COUNT(*) n FROM extrato_lancamentos')
    conta('fluxo', "SELECT COUNT(*) n FROM fin_titulos WHERE status IN ('aberto','parcial') "
                   'AND vencimento <= CURDATE() + INTERVAL 7 DAY')
    conta('dre', "SELECT COUNT(DISTINCT MONTH(competencia)) n FROM fin_titulos "
                 "WHERE status <> 'cancelado' AND YEAR(competencia) = YEAR(CURDATE())")
    conta('categorias', 'SELECT COUNT(*) n FROM fin_categorias WHERE ativo = 1')
    conta('programacoes', 'SELECT COUNT(*) n FROM fin_programacoes WHERE ativo = 1')

    return {'cards': cards, 'counters': counters,
            'gerado_em_ms': int(_time.time() * 1000)}


@financeiro.route('/financeiro/api/home-destaques')
@permission_required('financeiro.index')
def api_home_destaques():
    """Números da home (carrossel + contadores). Cache de 60s por usuário."""
    uid = getattr(current_user, 'id', None)
    agora = _dt.now(_tz.utc).timestamp()
    with _FIN_HOME_LOCK:
        hit = _FIN_HOME_CACHE.get(uid)
        if hit and (agora - hit[0]) < _FIN_HOME_TTL_S:
            return jsonify(hit[1])
    payload = _fin_home_payload()
    with _FIN_HOME_LOCK:
        _FIN_HOME_CACHE[uid] = (agora, payload)
    return jsonify(payload)


# =======================================================================
# Programações (E2.3) — contas que se repetem todo mês
# =======================================================================
@financeiro.route('/financeiro/programacoes')
@permission_required('financeiro.programacoes')
def programacoes():
    from models.fin_titulo import FinProgramacao, FinCentroCusto
    emps, sel, mapa = _empresas_ctx()
    return render_template('financeiro/programacoes.html',
                           programacoes=FinProgramacao.listar(empresa_ids=sel),
                           categorias=FinCategoria.listar(),
                           centros=FinCentroCusto.listar(),
                           fin_empresas=emps, sel_empresas=sel, emp_mapa=mapa,
                           hoje=date.today())


@financeiro.route('/financeiro/programacoes/nova', methods=['POST'])
@permission_required('financeiro.programacoes')
def programacao_nova():
    from models.fin_titulo import FinProgramacao
    from models.fin_empresa import FinEmpresa
    f = request.form
    empresa_raw = (f.get('empresa_id') or '').strip()
    dia_raw = (f.get('dia_vencimento') or '').strip()
    erro = None
    valor = None
    if not empresa_raw.isdigit() or int(empresa_raw) not in FinEmpresa.ids_validos():
        erro = 'Escolha a empresa.'
    elif f.get('tipo') not in ('R', 'P'):
        erro = 'Escolha receber ou pagar.'
    elif not (f.get('descricao') or '').strip() or not (f.get('contraparte_nome') or '').strip():
        erro = 'Preencha descrição e contraparte.'
    elif not (f.get('categoria_id') or '').isdigit():
        erro = 'Escolha a categoria.'
    elif not dia_raw.isdigit() or not 1 <= int(dia_raw) <= 31:
        erro = 'Dia de vencimento entre 1 e 31.'
    else:
        try:
            valor = _dec_form(f.get('valor_esperado'))
            if valor <= 0:
                erro = 'Valor esperado deve ser maior que zero.'
        except InvalidOperation:
            erro = 'Valor esperado inválido.'
    if erro:
        flash(erro, 'danger')
        return redirect(url_for('financeiro.programacoes'))
    centro_raw = (f.get('centro_custo_id') or '').strip()
    pid = FinProgramacao.criar(
        empresa_id=int(empresa_raw), tipo=f.get('tipo'),
        descricao=f.get('descricao').strip(),
        contraparte_nome=f.get('contraparte_nome').strip(),
        contraparte_doc=(f.get('contraparte_doc') or '').strip() or None,
        categoria_id=int(f.get('categoria_id')),
        centro_custo_id=int(centro_raw) if centro_raw.isdigit() else None,
        valor_esperado=valor, dia_vencimento=int(dia_raw),
        variavel=f.get('natureza') == 'variavel')
    if pid:
        registrar('escrita.criou_programacao', 'financeiro',
                  tabela='fin_programacoes', registro_id=pid,
                  depois={'descricao': f.get('descricao').strip(),
                          'valor': str(valor), 'dia': int(dia_raw),
                          'variavel': f.get('natureza') == 'variavel'})
        flash('Programação criada — use "Gerar títulos do mês" para lançar.',
              'success')
    else:
        flash('Erro ao criar a programação.', 'danger')
    return redirect(url_for('financeiro.programacoes'))


@financeiro.route('/financeiro/programacoes/<int:pid>/atualizar', methods=['POST'])
@permission_required('financeiro.programacoes')
def programacao_atualizar(pid):
    from models.fin_titulo import FinProgramacao
    p = FinProgramacao.get(pid)
    if not p:
        flash('Programação não encontrada.', 'danger')
        return redirect(url_for('financeiro.programacoes'))
    acao = request.form.get('acao')
    if acao == 'ativo':
        FinProgramacao.atualizar(pid, ativo=not p['ativo'])
        flash('Programação reativada.' if not p['ativo']
              else 'Programação pausada — não gera mais títulos.', 'success')
    elif acao == 'editar':
        try:
            valor = _dec_form(request.form.get('valor_esperado'))
        except InvalidOperation:
            flash('Valor inválido.', 'danger')
            return redirect(url_for('financeiro.programacoes'))
        dia_raw = (request.form.get('dia_vencimento') or '').strip()
        if not dia_raw.isdigit() or not 1 <= int(dia_raw) <= 31:
            flash('Dia de vencimento entre 1 e 31.', 'danger')
            return redirect(url_for('financeiro.programacoes'))
        FinProgramacao.atualizar(
            pid, valor_esperado=valor, dia_vencimento=int(dia_raw),
            variavel=request.form.get('natureza') == 'variavel')
        flash('Programação atualizada.', 'success')
    registrar('escrita.alterou_programacao', 'financeiro',
              tabela='fin_programacoes', registro_id=pid,
              antes={'valor_esperado': str(p['valor_esperado']),
                     'ativo': bool(p['ativo'])},
              depois={'acao': acao})
    return redirect(url_for('financeiro.programacoes'))


@financeiro.route('/financeiro/programacoes/gerar', methods=['POST'])
@permission_required('financeiro.programacoes')
def programacoes_gerar():
    from models.fin_titulo import FinProgramacao
    comp = (request.form.get('competencia') or '').strip()   # YYYY-MM
    if not re.match(r'^\d{4}-\d{2}$', comp):
        flash('Informe o mês para gerar.', 'danger')
        return redirect(url_for('financeiro.programacoes'))
    ano, mes = int(comp[:4]), int(comp[5:7])
    gerados, ja_existiam, nomes = FinProgramacao.gerar_mes(ano, mes)
    registrar('escrita.gerou_programacoes', 'financeiro', tabela='fin_titulos',
              depois={'competencia': comp, 'gerados': gerados,
                      'ja_existiam': ja_existiam})
    if gerados:
        flash(f'{gerados} título(s) de {mes:02d}/{ano} gerados '
              f'({", ".join(nomes[:6])}{"..." if len(nomes) > 6 else ""}); '
              f'{ja_existiam} já existiam.', 'success')
    else:
        flash(f'Nada novo para {mes:02d}/{ano}: {ja_existiam} título(s) já '
              'existiam (gerar de novo não duplica).', 'warning')
    return redirect(url_for('financeiro.programacoes'))


# =======================================================================
# Minhas Empresas (E2.1) — quem participa do financeiro multiempresa
# =======================================================================
@financeiro.route('/financeiro/empresas')
@permission_required('financeiro.empresas')
def empresas():
    """Minhas empresas em cartões (21/11/2026, Anderson: "repaginadas... bem elegantes"), com a Configuração
    fiscal dentro de cada uma. Só dado gravado: o medidor "N de 5 prontos" consulta o governo e fica na própria
    Configuração fiscal."""
    from models.fin_empresa import FinEmpresa
    from models.nfse_emissao import NfseConfig
    from models.dfe_certificado import DfeCertificado
    from utils.db_helper import execute_query as _q
    from utils.titulos_receber import brl as _brl
    emissor_rot = {'nacional': 'Emissor Nacional (Sefin)', 'sp': 'Prefeitura de São Paulo'}
    hoje = date.today()
    lista = FinEmpresa.listar(apenas_ativas=False)
    extra = {r['id']: r for r in (_q(
        """SELECT c.id, c.cpf_cnpj, c.regime_tributario FROM clientes c
            WHERE c.id IN (SELECT cliente_id FROM fin_empresas)""", fetch=True) or [])}
    contas = {r['empresa_id']: int(r['n']) for r in (_q(
        'SELECT empresa_id, COUNT(*) n FROM fin_contas WHERE ativo = 1 GROUP BY empresa_id', fetch=True) or [])}
    notas = {r['empresa_id']: r for r in (_q(
        'SELECT empresa_id, COUNT(*) n, MAX(dh_emissao) ult FROM nfse_emitidas GROUP BY empresa_id', fetch=True) or [])}
    ender = {}
    for r in (_q("""SELECT cliente_id, cidade, estado FROM enderecos_clientes
                   WHERE cliente_id IN (SELECT cliente_id FROM fin_empresas)
                   ORDER BY principal DESC, (tipo = 'COMERCIAL') DESC, id""", fetch=True) or []):
        ender.setdefault(r['cliente_id'], r)          # o primeiro é o principal/comercial
    aberto = {r['empresa_id']: r for r in (_q(
        """SELECT empresa_id, COUNT(*) n, SUM(valor - valor_baixado) v FROM fin_titulos
            WHERE tipo = 'R' AND status IN ('aberto', 'parcial') GROUP BY empresa_id""", fetch=True) or [])}
    for e in lista:
        cid = e['cliente_id']
        x = extra.get(cid) or {}
        e['cpf_cnpj'] = x.get('cpf_cnpj') or ''
        e['regime_tributario'] = x.get('regime_tributario') or ''
        t = ender.get(cid) or {}
        e['cidade'], e['uf'] = (t.get('cidade') or '').title(), t.get('estado') or ''
        e['contas'] = contas.get(cid, 0)
        n = notas.get(cid) or {}
        e['notas'] = int(n.get('n') or 0)
        e['ultima_nota'] = n['ult'].strftime('%d/%m') if n.get('ult') else ''
        a = aberto.get(cid) or {}
        e['aberto_n'] = int(a.get('n') or 0)
        e['aberto_fmt'] = _brl(float(a.get('v') or 0)) if a.get('n') else ''
        cfg = NfseConfig.get(cid) or {}
        try:
            cert = DfeCertificado.get_by_cliente(cid) or {}
        except Exception:
            cert = {}
        val = cert.get('validade')
        if hasattr(val, 'date') and not isinstance(val, date):
            val = val.date()
        if not val:
            c_st, c_dias = 'sem', None
        elif val < hoje:
            c_st, c_dias = 'vencido', 0
        elif (val - hoje).days <= 30:
            c_st, c_dias = 'vence', (val - hoje).days
        else:
            c_st, c_dias = 'ok', (val - hoje).days
        e['fiscal'] = {
            'salva': bool(cfg), 'emissor_rot': emissor_rot.get(cfg.get('emissor') or 'nacional', cfg.get('emissor') or ''),
            'serie': cfg.get('serie_nacional') or cfg.get('serie_sp') or '',
            'liberado_em': cfg['liberado_em'].strftime('%d/%m/%Y') if cfg.get('liberado_em') else '',
            'atualizado_em': cfg['atualizado_em'].strftime('%d/%m/%Y') if cfg.get('atualizado_em') else '',
            'cert': c_st, 'cert_dias': c_dias, 'cert_validade': val.strftime('%d/%m/%Y') if val else '',
        }
    from utils.acesso import pode_rota as _pode
    ctx_contas = _contas_ctx() if _pode('financeiro.contas') else {}   # 21/11/2026: as contas bancárias moram aqui
    if ctx_contas:
        # arquivo de conta desconhecida: se as palavras do nome batem com UMA empresa do financeiro, ela já vem marcada
        import re as _re
        sug = {}
        for p in ctx_contas['dados']['pend']:
            if p.get('empresa_id'):
                continue
            base = _re.sub(r'\.[a-z0-9]+$', '', (p['arquivo'] or '').lower())
            pal = [w for w in _re.split(r'[\s\-_.]+', base) if len(w) >= 2 and not _re.search(r'\d', w)
                   and w not in ('de', 'da', 'do', 'das', 'dos', 'e', 'ltda', 'me', 'extrato', 'ofx', 'pdf')]
            if not pal:
                continue
            hits = [e['cliente_id'] for e in lista if e['ativo'] and all(w.upper() in (e.get('nome_razao_social') or '').upper() for w in pal)]
            if len(hits) == 1:
                sug[p['id']] = hits[0]
        ctx_contas['dados']['sugestao_emp'] = sug
    return render_template('financeiro/empresas.html', empresas=lista, sugestoes=_sugestoes_extrato(), **ctx_contas,
                           ativas=sum(1 for e in lista if e['ativo']), inativas=sum(1 for e in lista if not e['ativo']))


def _buscar_cadastro_empresa(q, limite=12):
    """Busca do "Adicionar empresa" (21/11/2026 — Anderson: "não consegui incluir essa empresa... precisamos
    melhorar"): cada palavra precisa aparecer na razão social OU no nome fantasia (em qualquer ordem: "ma pecas"
    acha "MA PECAS E EQUIPAMENTOS"); número do cliente e CNPJ/CPF também valem. Volta os já marcados com 'ja'."""
    import re as _re
    from models.fin_empresa import FinEmpresa
    from utils.db_helper import execute_query as _q
    q = (q or '').strip()
    dig = ''.join(ch for ch in q if ch.isdigit())
    palavras = [w for w in _re.split(r'[\s\-_.,/]+', q) if w][:6]
    if not palavras:
        return []
    conds, args = [], []
    for w in palavras:
        conds.append('(c.nome_razao_social LIKE %s OR c.nome_fantasia LIKE %s)')
        args += [f'%{w}%', f'%{w}%']
    where = '(' + ' AND '.join(conds) + ')'
    if dig:
        where += " OR c.numero_cliente = %s"
        args.append(dig)
        if len(dig) >= 5:
            where += " OR REPLACE(REPLACE(REPLACE(c.cpf_cnpj, '.', ''), '-', ''), '/', '') LIKE %s"
            args.append(f'%{dig}%')
    rows = _q(f"""SELECT c.id, c.numero_cliente, c.nome_razao_social AS nome, c.nome_fantasia AS fantasia, c.cpf_cnpj AS doc,
                         COALESCE(c.acesso_reservado, 0) AS reservada, COALESCE(c.situacao, 'ATIVO') AS situacao
                    FROM clientes c WHERE {where}
                   ORDER BY (COALESCE(c.situacao, 'ATIVO') = 'INATIVO'), (c.nome_razao_social LIKE %s) DESC, c.nome_razao_social LIMIT {int(limite)}""",
              tuple(args) + (palavras[0] + ' %',), fetch=True) or []
    ja = {e['cliente_id'] for e in FinEmpresa.listar(apenas_ativas=False)}
    for r in rows:
        r['ja'] = r['id'] in ja
        r['reservada'] = bool(r['reservada'])
    return rows


@financeiro.route('/financeiro/empresas/buscar')
@permission_required('financeiro.empresas')
def empresas_buscar():
    q = (request.args.get('q') or '').strip()
    if len(q) < 2:
        return jsonify([])
    return jsonify(_buscar_cadastro_empresa(q))


def _sugestoes_extrato():
    """Extrato que chegou sem dono (conta desconhecida): o nome do arquivo costuma trazer a empresa
    ("ma-pecas-e-equipamentos_01012026..."). Se as palavras do nome acham UM cadastro fora do financeiro, sugere."""
    import re as _re
    from utils.db_helper import execute_query as _q
    pend = _q("""SELECT id, arquivo, banco_nome, conta, qtd_lancamentos, periodo FROM fin_extrato_pendencias
                  WHERE status = 'aberta' AND empresa_id IS NULL AND motivo LIKE 'conta desconhecida%%'
                  ORDER BY id DESC LIMIT 10""", fetch=True) or []
    out = []
    for p in pend:
        base = _re.sub(r'\.[a-z0-9]+$', '', (p['arquivo'] or '').lower())
        palavras = [w for w in _re.split(r'[\s\-_.]+', base) if len(w) >= 2 and not _re.search(r'\d', w)
                    and w not in ('de', 'da', 'do', 'das', 'dos', 'e', 'a', 'o', 'ltda', 'me', 'eireli', 'sa', 'extrato', 'ofx')]
        if not palavras:
            continue
        achou = [r for r in _buscar_cadastro_empresa(' '.join(palavras), limite=3) if not r['ja']]
        if len(achou) == 1:
            out.append({'pend': p, 'cli': achou[0]})
    return out


@financeiro.route('/financeiro/empresas/marcar', methods=['POST'])
@permission_required('financeiro.empresas')
def empresa_marcar():
    from models.fin_empresa import FinEmpresa
    from models.cliente import Cliente
    raw = (request.form.get('cliente_id') or '').strip()
    apelido = (request.form.get('apelido') or '').strip().upper()
    cli = Cliente.get_by_id(int(raw)) if raw.isdigit() else None
    if not cli:
        flash('Escolha um cadastro para marcar como empresa do financeiro.', 'danger')
    else:
        if not apelido:
            apelido = (cli.get('nome_razao_social') or '').split()[0][:40].upper()
        if FinEmpresa.marcar(int(raw), apelido):
            registrar('escrita.marcou_empresa_fin', 'financeiro',
                      tabela='fin_empresas',
                      depois={'cliente_id': int(raw), 'apelido': apelido})
            flash(f'{apelido} agora participa do financeiro.', 'success')
        else:
            flash('Esse cadastro já está marcado.', 'warning')
    return redirect(url_for('financeiro.empresas'))


@financeiro.route('/financeiro/empresas/<int:emp_id>/atualizar', methods=['POST'])
@permission_required('financeiro.empresas')
def empresa_atualizar(emp_id):
    from models.fin_empresa import FinEmpresa
    e = FinEmpresa.get(emp_id)
    if not e:
        flash('Empresa não encontrada.', 'danger')
        return redirect(url_for('financeiro.empresas'))
    acao = request.form.get('acao')
    if acao == 'apelido':
        novo_ap = (request.form.get('apelido') or '').strip().upper()
        if novo_ap:
            FinEmpresa.atualizar(emp_id, apelido=novo_ap)
            flash('Apelido atualizado.', 'success')
    elif acao == 'consolidado':
        FinEmpresa.atualizar(emp_id, no_consolidado=not e['no_consolidado'])
        flash('Regra do consolidado atualizada.', 'success')
    elif acao == 'ativo':
        if e['ativo'] and FinEmpresa.tem_movimento(e['cliente_id']):
            # some dos chips e dos lançamentos NOVOS; o histórico continua
            FinEmpresa.atualizar(emp_id, ativo=False)
            flash('Empresa desativada — o histórico dela continua guardado.', 'success')
        else:
            FinEmpresa.atualizar(emp_id, ativo=not e['ativo'])
            flash('Empresa reativada.' if not e['ativo'] else 'Empresa desativada.',
                  'success')
    registrar('escrita.alterou_empresa_fin', 'financeiro', tabela='fin_empresas',
              registro_id=emp_id, depois={'acao': acao})
    return redirect(url_for('financeiro.empresas'))


# -----------------------------------------------------------------------
# Helpers
# -----------------------------------------------------------------------
def _preserve_filters():
    """Retorna os filtros ativos da query string para manter na redirect."""
    keys = ('empresa_id', 'conta_id', 'forma_recebimento_id',
            'status', 'data_inicio', 'data_fim', 'f_descricao')
    return {k: request.form.get(k) or request.args.get(k) or ''
            for k in keys}


# Notas fiscais de serviço (emissão) — rotas no MESMO blueprint, em arquivo
# próprio só pelo tamanho deste. Fica no fim: o módulo importa ``financeiro``
# e ``_empresas_ctx`` daqui.
from routes import financeiro_notas  # noqa: E402,F401
from routes import financeiro_cobranca  # noqa: E402,F401  (cobrança Efí e boletos, 02/11/2026)
from routes import financeiro_honorarios  # noqa: E402,F401  (contratos de honorários, 06/11/2026)
from routes import financeiro_lancamentos  # noqa: E402,F401  (lançamentos avulsos, aprovação e comissões, 06/11/2026)
from routes import financeiro_lote  # noqa: E402,F401  (lote mensal de honorários, 06/11/2026)
from routes import financeiro_contratos  # noqa: E402,F401  (contrato de prestação assinado pelo app, 06/11/2026)
from routes import financeiro_titulo_cobranca  # noqa: E402,F401  (gaveta da cobrança na tela Títulos, 15/11/2026)
from routes import financeiro_grupo_cobranca  # noqa: E402,F401  (cobrança do grupo de empresas de uma vez, 17/11/2026)
