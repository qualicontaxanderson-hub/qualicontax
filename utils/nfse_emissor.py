# -*- coding: utf-8 -*-
"""Emitir uma NFS-e a partir do que a tela mandou — o passo a passo inteiro.

Dois caminhos, escolhidos pela SÉRIE (cada série pertence a um emissor):

* **nacional** — DPS assinada, POST no Sefin Nacional (``nfse_adn.emissao``).
  Provado em 31/10/2026 na produção restrita (série 99 nº 7, autorizada).
* **sp** — RPS assinado, ``EnvioRPS`` na prefeitura de São Paulo
  (``nfse_sp``). O lote de TESTE passou (série QC nº 1); a emissão REAL ainda
  não foi disparada por aqui.

Ordem que não muda: (1) reservar o número e gravar o rascunho na mesma
transação; (2) montar e assinar; (3) enviar; (4) gravar a resposta — autorizada,
rejeitada ou erro de transporte. Depois do passo 1 a linha de ``nfse_emitidas``
existe SEMPRE: uma rejeição fica registrada com o motivo, e um número nunca
se perde sem rastro.

O XML da NFS-e autorizada vai para o Dropbox só em produção (ambiente 1), na
mesma pasta NFSE da captura — a captura vai encontrar a mesma chave depois e
sobrescrever com o mesmo conteúdo. Nota de teste (ambiente 2) fica só no banco
(``raw_resposta`` traz o XML gzipado que o Sefin devolveu).
"""
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from lxml import etree

from utils.db_helper import execute_query
from utils.integrations.nfse_adn import numeracao

logger = logging.getLogger(__name__)

FUSO = timezone(timedelta(hours=-3))
#: Folga entre a hora que vai no XML e a hora real (07/12/2026). O ADN recusa com E0008 ("data de emissão
#: posterior à data do processamento") quando o relógio dele está uns segundos atrás do nosso: nesse dia, toda
#: DPS que chegou lá 2 s depois de marcada foi recusada e toda que chegou 3 s ou mais depois passou (7 recusas
#: da Congonhas Park). Marcar 1 minuto antes não muda nada para ninguém e deixa de depender do relógio alheio.
FOLGA_RELOGIO = timedelta(seconds=60)


def agora_para_envio():
    """Hora de Brasília, sem microssegundos, 1 minuto atrás — sem voltar para o dia anterior (a competência e a
    numeração olham o dia; perto da meia-noite a folga encolhe até zero em vez de mudar a data)."""
    agora = datetime.now(FUSO).replace(microsecond=0)
    recuado = agora - FOLGA_RELOGIO
    inicio_do_dia = agora.replace(hour=0, minute=0, second=0)
    return recuado if recuado >= inicio_do_dia else inicio_do_dia


class PedidoInvalido(Exception):
    """Falta ou erro em campo do pedido — a tela mostra a mensagem como veio."""


def _dig(v):
    return re.sub(r'\D', '', str(v or ''))


def _dec(v, nome, minimo=None):
    try:
        d = Decimal(str(v or '0').replace('.', '').replace(',', '.')) if isinstance(v, str) and ',' in str(v) \
            else Decimal(str(v or '0'))
    except (InvalidOperation, ValueError):
        raise PedidoInvalido(f'{nome}: valor inválido ({v!r}).')
    if minimo is not None and d < minimo:
        raise PedidoInvalido(f'{nome}: precisa ser pelo menos {minimo}.')
    return d.quantize(Decimal('0.01'))


@dataclass
class Pedido:
    """O que a tela manda. Tudo que o padrão da empresa preenche pode vir alterado."""
    empresa_id: int
    serie: str
    competencia: date
    # tomador
    tomador_doc: str
    tomador_nome: str
    tomador_ibge: str
    tomador_cep: str = ''
    tomador_logradouro: str = ''
    tomador_numero: str = ''
    tomador_complemento: str = ''
    tomador_bairro: str = ''
    tomador_uf: str = ''
    tomador_email: str = ''
    tomador_fone: str = ''
    tomador_im: str = ''
    tomador_cliente_id: int = None
    # serviço
    descricao: str = ''
    cod_trib_nac: str = ''
    cod_trib_mun: str = ''
    cod_nbs: str = ''
    cod_servico_sp: str = ''
    loc_prestacao: str = ''
    # valores
    valor_servico: Decimal = Decimal('0')
    trib_issqn: int = 1
    iss_retido: bool = False
    aliquota_iss: Decimal = None
    ret_pis: Decimal = Decimal('0')
    ret_cofins: Decimal = Decimal('0')
    ret_inss: Decimal = Decimal('0')
    ret_irrf: Decimal = Decimal('0')
    ret_csll: Decimal = Decimal('0')
    # reforma
    ibscbs_cst: str = '000'
    ibscbs_cclasstrib: str = '000001'
    ibscbs_cind_op: str = '100301'
    ibscbs_ind_dest: int = 0
    ibscbs_ind_final: int = 0
    fin_nfse: int = 0
    # ligação
    fin_titulo_id: int = None
    servico_id: int = None          # nfse_servicos.id do primeiro serviço com nota (compatibilidade)
    itens: list = field(default_factory=list)   # [{servico_id, nome, valor, emite_nota}] — o que foi cobrado
    valor_boleto: Decimal = None    # soma de TODOS os itens (nota + só boleto); o boleto vem na próxima fase
    origem: str = 'manual'
    recibo: str = ''                # nº do recibo de papel (RPS do talão) que esta nota substitui (17/11/2026)
    numero_pedido: int = None       # a DPS sai com este número se for maior que o último da série (o do recibo)
    extras: dict = field(default_factory=dict)

    @property
    def total_retencoes(self):
        return sum((self.ret_pis, self.ret_cofins, self.ret_inss, self.ret_irrf, self.ret_csll), Decimal('0'))


def _brl(v):
    v = Decimal(str(v)).quantize(Decimal('0.01'))
    s = '{:,.2f}'.format(abs(v)).replace(',', 'X').replace('.', ',').replace('X', '.')
    return ('-' if v < 0 else '') + 'R$ ' + s   # hífen simples: o XML da nota fica só com caracteres comuns


def texto_itemizado(cabecalho, linhas, total, limite=1000):
    """Texto da nota discriminado: cabeçalho, uma linha por item ("Serviço 1 · R$ 10,00"; desconto negativo
    "Desconto · -R$ 100,00") e "Total · R$ 960,00". Passou de ``limite``, corta itens do fim e avisa quantos ficaram
    de fora; cabeçalho e total ficam sempre."""
    cab = (cabecalho or '').strip()
    partes = ['%s · %s' % ((n or 'Serviço').strip()[:120], _brl(v)) for n, v in linhas]
    rodape = 'Total · %s' % _brl(total)

    def monta(ps, fora=0):
        corpo = ps + (['… e mais %d ite%s' % (fora, 'm' if fora == 1 else 'ns')] if fora else [])
        return '\n'.join([cab] + corpo + [rodape]) if cab else '\n'.join(corpo + [rodape])
    txt = monta(partes)
    n = len(partes)
    while len(txt) > limite and n > 0:
        n -= 1
        txt = monta(partes[:n], len(partes) - n)
    return txt[:limite]


def pedido_do_form(f, empresa_id, cfg):
    """Monta o ``Pedido`` a partir do formulário (``request.form``), validando o essencial."""
    def g(k, padrao=''):
        v = f.get(k)
        return (v.strip() if isinstance(v, str) else v) if v not in (None, '') else padrao

    serie = g('serie').upper()
    if not serie:
        raise PedidoInvalido('Escolha a série da nota.')
    try:
        comp = date.fromisoformat(g('competencia') or date.today().isoformat())
    except ValueError:
        raise PedidoInvalido('Data do serviço (competência) inválida.')
    if comp > date.today():
        raise PedidoInvalido('A data do serviço não pode ser depois de hoje.')
    # O tomador é SEMPRE alguém do cadastro (cliente ou avulso) — decisão de 02/11/2026.
    # A tela não digita tomador: mostra a ficha; aqui o cadastro é relido na hora de
    # emitir, para a nota sair com o que está lá (corrigiu no cadastro, corrigiu para todas).
    cid = g('tomador_cliente_id')
    if not str(cid).isdigit():
        raise PedidoInvalido('Escolha quem recebe a nota no cadastro (cliente ou avulso).')
    from models.nfse_emissao import tomador_do_cliente
    t = tomador_do_cliente(int(cid))
    if not t:
        raise PedidoInvalido('O cadastro escolhido como tomador não existe mais.')
    faltas = t.get('faltas') or []
    obrig = [x['texto'] for x in faltas if x['nivel'] == 'obrigatorio']
    if obrig:
        raise PedidoInvalido('O cadastro do tomador está sem ' + ' e '.join(obrig)
                             + '. Complete o cadastro e emita de novo.')
    doc, nome = t['documento'], t['nome']
    # Endereço: o governo só aceita o bloco inteiro (CEP, rua, número, bairro e município).
    # Cadastro pela metade = a nota sai SEM endereço (o IBS/CBS sai pelo local da prestação);
    # o município (IBGE) fica, porque sozinho não faz mal e diz a cidade do tomador.
    endereco_ok = not any(x['nivel'] == 'endereco' for x in faltas)
    ibge = t['ibge'] if len(t.get('ibge') or '') == 7 else ''
    cep = t['cep'] if endereco_ok else ''
    end = (lambda k: (t.get(k) or '')) if endereco_ok else (lambda k: '')
    # Itens (02/11/2026): vários serviços por nota. Cada um entra na nota ou vai só no boleto
    # (taxa repassada, emite_nota = 0 no catálogo). A nota soma SÓ os que entram; o boleto, todos.
    def lista(k):
        if hasattr(f, 'getlist'):
            return f.getlist(k)
        v = f.get(k)
        return v if isinstance(v, list) else ([v] if v not in (None, '') else [])
    itens, valor_boleto, servico_nf = [], None, None
    ids, vals = lista('item_servico_id'), lista('item_valor')
    flags = lista('item_emite_nota')       # 11/12/2026: quem chama pode dizer item a item se entra na nota (Lançamentos: decisão de quem aprova)
    if vals:
        from models.nfse_emissao import NfseServico
        catalogo = {s['id']: s for s in NfseServico.listar(empresa_id)}
        for i, (sid_i, v) in enumerate(zip(ids, vals), 1):
            if not str(v).strip() and not str(sid_i).strip():
                continue
            s = catalogo.get(int(sid_i)) if str(sid_i).isdigit() else None
            if str(sid_i).isdigit() and not s:
                raise PedidoInvalido(f'Item {i}: serviço não está mais na lista da empresa.')
            vd = _dec(v, f'Valor do item {i}' + (f' ({s["nome"]})' if s else ''), Decimal('0.01'))
            entra = (str(flags[i - 1]) == '1') if len(flags) == len(vals) else ((str(s.get('emite_nota', 1)) != '0') if s else True)
            itens.append({'servico_id': s['id'] if s else None, 'nome': s['nome'] if s else 'Serviço', 'valor': str(vd), 'emite_nota': entra})
            if s and itens[-1]['emite_nota'] and not servico_nf:
                servico_nf = s
        if not itens:
            raise PedidoInvalido('Informe ao menos um serviço com valor.')
        valor = sum((Decimal(i['valor']) for i in itens if i['emite_nota']), Decimal('0'))
        valor_boleto = sum((Decimal(i['valor']) for i in itens), Decimal('0'))
        if valor <= 0:
            raise PedidoInvalido('Nenhum item entra na nota fiscal: todos são "só no boleto". '
                                 'Taxa repassada não gera nota.')
    else:
        valor = _dec(g('valor_servico'), 'Valor do serviço', Decimal('0.01'))
    descricao = g('descricao')
    if not descricao:
        raise PedidoInvalido('Informe a descrição do serviço.')
    # 21/11/2026 (Anderson): "está configurado saindo as 5 linhas na nota?" — a NFS-e tem um valor e um texto só, então
    # o texto discrimina: cada serviço com o valor, o desconto como linha própria e o total. ``linhas_nota`` (JSON
    # [[nome, valor], ...], valor negativo = desconto) vem do lote e do lançamento, que conhecem o bruto; sem ele,
    # a Nova cobrança com mais de um item discrimina os próprios itens.
    linhas = []
    lj = g('linhas_nota')
    if lj:
        import json as _json
        try:
            linhas = [(str(n), Decimal(str(v))) for n, v in _json.loads(lj)]
        except (ValueError, TypeError):
            linhas = []
    elif len([i for i in itens if i['emite_nota']]) > 1:
        linhas = [(i['nome'], Decimal(i['valor'])) for i in itens if i['emite_nota']]
    if len(linhas) > 1:
        descricao = texto_itemizado(descricao, linhas, valor)
    aliq = g('aliquota_iss')
    aliq = _dec(aliq, 'Alíquota do ISS', Decimal('0')) if aliq not in ('', None) else None
    tid = g('fin_titulo_id')
    sid = servico_nf['id'] if servico_nf else g('servico_id')
    return Pedido(
        empresa_id=int(empresa_id), serie=serie, competencia=comp,
        tomador_doc=doc, tomador_nome=nome[:150], tomador_ibge=ibge, tomador_cep=cep,
        tomador_logradouro=end('logradouro')[:255], tomador_numero=(end('numero') or 'S/N')[:60],
        tomador_complemento=end('complemento')[:156], tomador_bairro=end('bairro')[:60],
        tomador_uf=(t.get('uf') or '')[:2].upper(), tomador_email=(t.get('email') or '')[:80],
        tomador_fone=_dig(t.get('fone') or ''), tomador_im=_dig(t.get('inscricao_municipal') or ''),
        tomador_cliente_id=int(cid),
        descricao=descricao[:1000],
        cod_trib_nac=_dig(g('cod_trib_nac', cfg.get('cod_trib_nac'))),
        cod_trib_mun=_dig(g('cod_trib_mun', cfg.get('cod_trib_mun') or '')),
        cod_nbs=_dig(g('cod_nbs', cfg.get('cod_nbs') or '')),
        cod_servico_sp=_dig(g('cod_servico_sp', cfg.get('cod_servico_sp') or '')),
        loc_prestacao=_dig(g('loc_prestacao', cfg.get('municipio_ibge') or '')),
        valor_servico=valor,
        trib_issqn=int(g('trib_issqn', 1) or 1),
        iss_retido=g('iss_retido') in ('1', 'on', 'true'),
        aliquota_iss=aliq,
        ret_pis=_dec(g('ret_pis'), 'PIS retido', Decimal('0')), ret_cofins=_dec(g('ret_cofins'), 'COFINS retida', Decimal('0')),
        ret_inss=_dec(g('ret_inss'), 'INSS retido', Decimal('0')), ret_irrf=_dec(g('ret_irrf'), 'IR retido', Decimal('0')),
        ret_csll=_dec(g('ret_csll'), 'CSLL retida', Decimal('0')),
        ibscbs_cst=_dig(g('ibscbs_cst', cfg.get('ibscbs_cst') or '000')).zfill(3),
        ibscbs_cclasstrib=_dig(g('ibscbs_cclasstrib', cfg.get('ibscbs_cclasstrib') or '000001')).zfill(6),
        ibscbs_cind_op=_dig(g('ibscbs_cind_op', cfg.get('ibscbs_cind_op') or '100301')).zfill(6),
        ibscbs_ind_dest=int(g('ibscbs_ind_dest', cfg.get('ibscbs_ind_dest') or 0) or 0),
        # consumidor final: o que a tela mandou; sem a tela, pessoa física é consumidor final
        ibscbs_ind_final=int(g('ibscbs_ind_final', t.get('ind_final', 0)) or 0),
        fin_titulo_id=int(tid) if str(tid).isdigit() else None,
        servico_id=int(sid) if str(sid).isdigit() else None,
        itens=itens, valor_boleto=valor_boleto,
    )


def emissor_da_serie(cfg, serie):
    """A série diz o caminho: a série da prefeitura de SP vai pelo RPS; as demais vão pela DPS
    nacional — ao Sefin ou, quando a matriz diz 'fiorilli', ao ISSWeb do município (06/11/2026)."""
    if cfg.get('serie_sp') and str(serie).upper() == str(cfg['serie_sp']).upper():
        return 'sp'
    return 'fiorilli' if (cfg.get('emissor') or '') == 'fiorilli' else 'nacional'


# ---------------------------------------------------------------------------
# A emissão
# ---------------------------------------------------------------------------
def emitir(pedido: Pedido, cfg: dict, usuario_id=None) -> dict:
    """Executa a emissão e devolve a linha final de ``nfse_emitidas``.

    Levanta ``PedidoInvalido`` antes de reservar número (nada gravado) e
    ``numeracao.SerieNaoCadastrada``/``SerieInativa`` idem. Depois da reserva
    NÃO levanta: qualquer falha vira ``situacao='erro'`` na linha.
    """
    from utils.integrations.nfse_adn import client as adn
    emissor = emissor_da_serie(cfg, pedido.serie)
    if emissor == 'sp' and not _dig(cfg.get('inscricao_municipal')):
        raise PedidoInvalido('A prefeitura de São Paulo exige a inscrição municipal da empresa na configuração.')
    if emissor == 'sp' and not pedido.cod_servico_sp:
        raise PedidoInvalido('Informe o código de serviço da prefeitura (ex.: 3476).')
    if emissor == 'fiorilli' and not (cfg.get('ws_url') or '').strip():
        raise PedidoInvalido('Falta o endereço do webservice da prefeitura (ISSWeb) na configuração.')
    if emissor in ('nacional', 'fiorilli') and len(pedido.cod_trib_nac) != 6:
        raise PedidoInvalido('Código de tributação nacional precisa ter 6 dígitos (ex.: 171901).')
    # Regra E0932 (04/12/2026, FDF GESTAO nº 5: notas 4 e 5 recusadas): indicador de IMÓVEL
    # exige o grupo do imóvel na DPS, que o sistema não preenche. Barrar aqui não gasta número.
    from utils.nfse_servicos import INDOP_IMOVEL, nome_indop, indop_sugerido
    if emissor == 'nacional' and pedido.ibscbs_cind_op in INDOP_IMOVEL:
        sug = indop_sugerido(pedido.cod_trib_nac)
        sug = sug if sug not in INDOP_IMOVEL else '100301'
        raise PedidoInvalido(
            f'O indicador da operação {nome_indop(pedido.ibscbs_cind_op)} exige os dados do imóvel '
            f'na nota, e o sistema ainda não preenche esse grupo: o governo recusaria a nota. '
            f'Se o serviço não é sobre um imóvel, troque o indicador para {nome_indop(sug)} em '
            f'Configuração fiscal › Serviço › Avançado e emita de novo. Nenhum número da série foi gasto.')

    cert = adn.resolver_certificado(pedido.empresa_id)      # SemCertificado se não houver
    dps_json = _pedido_json(pedido)
    emitida_id, numero = numeracao.reservar_dps(
        pedido.empresa_id, pedido.serie, cnpj_emitente=cert.cnpj, criado_por=usuario_id,
        origem=pedido.origem, fin_titulo_id=pedido.fin_titulo_id, dps_json=dps_json,
        numero_pedido=pedido.numero_pedido)
    agora = agora_para_envio()
    _gravar_rascunho(emitida_id, pedido, cfg, emissor, agora)

    try:
        if emissor in ('nacional', 'fiorilli'):
            _enviar_nacional(emitida_id, numero, pedido, cfg, cert, agora, via=emissor)
        else:
            _enviar_sp(emitida_id, numero, pedido, cfg, agora)
    except Exception as exc:                      # rede, certificado, bug — nunca some
        logger.exception('[nfse-emissao] falha ao enviar nfse_emitidas id %s', emitida_id)
        execute_query(
            "UPDATE nfse_emitidas SET situacao = 'erro', erro_ultimo = %s, tentativas = tentativas + 1, "
            " enviado_em = NOW(), atualizado_em = NOW() WHERE id = %s",
            (f'{exc.__class__.__name__}: {exc}'[:2000], emitida_id))
    linha = execute_query('SELECT * FROM nfse_emitidas WHERE id = %s', (emitida_id,), fetch=True, fetch_one=True)
    if linha and linha['situacao'] == 'autorizada' and pedido.fin_titulo_id:
        execute_query('UPDATE fin_titulos SET nfse_id = %s WHERE id = %s AND nfse_id IS NULL',
                      (emitida_id, pedido.fin_titulo_id))
    return linha


def _pedido_json(p: Pedido) -> str:
    d = {k: (str(v) if isinstance(v, (Decimal, date)) else v) for k, v in p.__dict__.items() if k != 'extras'}
    return json.dumps(d, ensure_ascii=False)


def _gravar_rascunho(emitida_id, p: Pedido, cfg, emissor, agora):
    execute_query(
        """UPDATE nfse_emitidas SET emissor = %s, dh_emissao = %s, competencia = %s, loc_emissao = %s,
                  loc_prestacao = %s, op_simp_nac = %s, reg_ap_trib_sn = %s, reg_esp_trib = %s,
                  tomador_doc = %s, tomador_nome = %s, tomador_municipio = %s, tomador_email = %s,
                  cod_trib_nac = %s, cod_trib_mun = %s, cod_nbs = %s, descricao = %s,
                  valor_servico = %s, iss_retido = %s, aliquota_iss = %s, total_retencoes = %s,
                  ibscbs_cst = %s, ibscbs_cclasstrib = %s, ibscbs_fin_nfse = %s, ibscbs_cind_op = %s,
                  ibscbs_ind_dest = %s, recibo_numero = %s, atualizado_em = NOW()
            WHERE id = %s""",
        (emissor, agora.replace(tzinfo=None), p.competencia, _dig(cfg.get('municipio_ibge')) or None,
         p.loc_prestacao or _dig(cfg.get('municipio_ibge')) or None,
         cfg.get('op_simp_nac'), cfg.get('reg_ap_trib_sn'), cfg.get('reg_esp_trib'),
         p.tomador_doc or None, p.tomador_nome or None, p.tomador_ibge or None, p.tomador_email or None,
         p.cod_trib_nac or None, p.cod_trib_mun or None, p.cod_nbs or None, p.descricao,
         p.valor_servico, 1 if p.iss_retido else 0, p.aliquota_iss, p.total_retencoes or None,
         p.ibscbs_cst, p.ibscbs_cclasstrib, p.fin_nfse, p.ibscbs_cind_op, p.ibscbs_ind_dest,
         (p.recibo or None), emitida_id))


# --- nacional ---------------------------------------------------------------
# Municípios cujo CNC não tem cadastro complementar: mandar a IM do prestador é recusado (E0120).
MUNICIPIOS_SEM_IM = {'3550308',      # São Paulo (E0120, 31/10/2026)
                     '3547809'}      # Santo André (E0120, 10/11/2026, Rede M6 nº 35)


def montar_dps(numero, p: Pedido, cfg, cert, agora, amb):
    """O ``DPS`` desta nota — única montagem, usada no envio e na prévia (06/11/2026)."""
    from utils.integrations.nfse_adn import dps as D
    fora_do_simples = cfg.get('op_simp_nac') == 1
    d = D.DPS(
        tp_amb=int(amb), serie=p.serie, numero=numero, dh_emissao=agora, competencia=p.competencia,
        loc_emissao=_dig(cfg['municipio_ibge']),
        # IM do prestador: depende do município. São Paulo não tem cadastro complementar no CNC e
        # RECUSA a IM (E0120, 31/10/2026); Goiatuba EXIGE (E0116, 06/11/2026). Vai quando a matriz
        # tem e o município não está em MUNICIPIOS_SEM_IM.
        prestador=D.Pessoa(documento=cert.cnpj, email=cfg.get('email_remetente') or '',
                           inscricao_municipal=('' if _dig(cfg.get('municipio_ibge')) in MUNICIPIOS_SEM_IM
                                                else _dig(cfg.get('inscricao_municipal')))),
        op_simp_nac=cfg['op_simp_nac'], reg_ap_trib_sn=cfg.get('reg_ap_trib_sn'), reg_esp_trib=cfg.get('reg_esp_trib') or 0,
        # IM do tomador também NÃO vai no nacional: é opcional no leiaute e o Sefin valida
        # contra o cadastro do município (mesma família do E0120). Só a prefeitura de SP usa.
        tomador=D.Pessoa(documento=p.tomador_doc, nome=p.tomador_nome, inscricao_municipal='',
                         cidade_ibge=p.tomador_ibge, cep=p.tomador_cep, logradouro=p.tomador_logradouro,
                         numero=p.tomador_numero, complemento=p.tomador_complemento, bairro=p.tomador_bairro,
                         fone=p.tomador_fone, email=p.tomador_email),
        loc_prestacao=p.loc_prestacao or _dig(cfg['municipio_ibge']),
        c_trib_nac=p.cod_trib_nac, c_trib_mun=p.cod_trib_mun, descricao=p.descricao, c_nbs=p.cod_nbs,
        # código interno do contribuinte: o título do Financeiro ou o nº do recibo de papel
        c_int_contrib=str(p.fin_titulo_id) if p.fin_titulo_id else (p.recibo or ''),
        valor_servico=p.valor_servico, trib_issqn=p.trib_issqn,
        tp_ret_issqn=2 if p.iss_retido else 1,
        # o Simples não informa alíquota; fora do Simples a alíquota declarada vai
        # 0 ou vazio = não informa: o governo aplica a alíquota do município (provado 06/11/2026)
        p_aliq=p.aliquota_iss if (cfg.get('op_simp_nac') == 1 and p.aliquota_iss) else None,
        ret_pis=p.ret_pis, ret_cofins=p.ret_cofins, ret_inss=p.ret_inss, ret_irrf=p.ret_irrf, ret_csll=p.ret_csll,
        fin_nfse=p.fin_nfse, ind_final=p.ibscbs_ind_final, c_ind_op=p.ibscbs_cind_op, ind_dest=p.ibscbs_ind_dest,
        cst=p.ibscbs_cst, c_class_trib=p.ibscbs_cclasstrib,
        leiaute=D.LEIAUTE_POR_AMBIENTE[int(amb)],
        # PIS/COFINS próprio da empresa fora do Simples (matriz): vai mesmo sem retenção.
        pc_cst=(_dig(cfg.get('piscofins_cst')) if fora_do_simples else ''),
        p_aliq_pis=(cfg.get('aliquota_pis') if fora_do_simples else None),
        p_aliq_cofins=(cfg.get('aliquota_cofins') if fora_do_simples else None),
    )
    return d


def _enviar_nacional(emitida_id, numero, p: Pedido, cfg, cert, agora, via='nacional'):
    """A DPS nacional — ao Sefin (``via='nacional'``) ou ao ISSWeb da Fiorilli do município
    (``via='fiorilli'``): mesma montagem, mesma assinatura, mesmo resultado; só o destino muda."""
    from utils.integrations.nfse_adn import client as adn, dps as D, emissao as E
    sess = adn.abrir_sessao(cert)
    x509, chave, _ = sess.material
    amb = execute_query('SELECT ambiente FROM nfse_emitidas WHERE id = %s', (emitida_id,),
                        fetch=True, fetch_one=True)['ambiente']
    d = montar_dps(numero, p, cfg, cert, agora, amb)
    xml = D.xml_dps(d)
    assinado = D.assinar_dps(xml, d.id, chave, x509)
    execute_query('UPDATE nfse_emitidas SET dps_id = %s, xml_dps = %s WHERE id = %s', (d.id, assinado, emitida_id))

    if via == 'fiorilli':
        from utils.integrations.nfse_fiorilli import nacional as FIO
        r = FIO.enviar_dps(cfg['ws_url'].strip(), assinado)
    else:
        r = E.emitir(sess, assinado, int(amb))
    bruto = json.dumps(r.bruto, ensure_ascii=False)
    if not r.ok:
        execute_query(
            "UPDATE nfse_emitidas SET situacao = 'rejeitada', raw_resposta = %s, erro_ultimo = %s, "
            " tentativas = tentativas + 1, enviado_em = NOW(), atualizado_em = NOW() WHERE id = %s",
            (bruto, _texto_erros(r.erros), emitida_id))
        return
    res = _resumo_nfse_nacional(r.xml_nfse)
    caminho = _arquivar(r.xml_nfse, p.empresa_id, r.chave_acesso, agora) if int(amb) == 1 else None
    execute_query(
        """UPDATE nfse_emitidas SET situacao = 'autorizada', chave_acesso = %s, numero_nfse = %s,
                  data_processamento = %s, cstat = %s, xmotivo = %s, raw_resposta = %s, erro_ultimo = NULL,
                  valor_liquido = %s, ibscbs_bc = %s, ibs_uf_aliq_efet = %s, ibs_uf_valor = %s,
                  ibs_mun_aliq_efet = %s, ibs_mun_valor = %s, ibs_total = %s, cbs_aliq_efet = %s, cbs_valor = %s,
                  valor_total_nf = %s, xml_nfse_path = %s, tentativas = tentativas + 1,
                  enviado_em = NOW(), autorizada_em = NOW(), atualizado_em = NOW()
            WHERE id = %s""",
        (r.chave_acesso, res.get('nNFSe'), res.get('dhProc'), res.get('cStat'),
         '; '.join(f'{c} {d}' for c, d, _ in r.alertas)[:500] or None, bruto,
         res.get('vLiq'), res.get('vBC'), res.get('pAliqEfetUF'), res.get('vIBSUF'), res.get('pAliqEfetMun'),
         res.get('vIBSMun'), res.get('vIBSTot'), res.get('pAliqEfetCBS'), res.get('vCBS'), res.get('vTotNF'),
         caminho, emitida_id))


def _texto_erros(erros):
    return ' | '.join(f'{c}: {d}' + (f' ({x})' if x else '') for c, d, x in erros)[:2000] or 'rejeitada sem código'


def _resumo_nfse_nacional(xml_nfse: str) -> dict:
    """Os números da NFS-e que a lista e o detalhe mostram, sem depender do parser da captura."""
    out = {}
    if not xml_nfse:
        return out
    try:
        root = etree.fromstring(xml_nfse.encode('utf-8') if isinstance(xml_nfse, str) else xml_nfse)
    except etree.XMLSyntaxError:
        return out
    inf = None
    for el in root.iter():
        if el.tag.split('}')[-1] == 'infNFSe':
            inf = el
            break
    if inf is None:
        return out

    def txt(nome, base=inf):
        for el in base.iter():
            if el.tag.split('}')[-1] == nome:
                return (el.text or '').strip()
        return None

    def dec(nome):
        v = txt(nome)
        try:
            return Decimal(v) if v not in (None, '') else None
        except InvalidOperation:
            return None

    out['nNFSe'] = txt('nNFSe')
    out['cStat'] = int(txt('cStat')) if (txt('cStat') or '').isdigit() else None
    dh = txt('dhProc')
    try:
        out['dhProc'] = datetime.fromisoformat(dh).astimezone(FUSO).replace(tzinfo=None) if dh else None
    except ValueError:
        out['dhProc'] = None
    # vLiq fica em infNFSe/valores; os de IBS/CBS em infNFSe/IBSCBS (primeira ocorrência de cada)
    for nome in ('vLiq', 'vBC', 'pAliqEfetUF', 'vIBSUF', 'pAliqEfetMun', 'vIBSMun', 'vIBSTot', 'pAliqEfetCBS',
                 'vCBS', 'vTotNF'):
        out[nome] = dec(nome)
    out['cLocalidadeIncid'] = txt('cLocalidadeIncid')
    return out


def _arquivar(xml_nfse, empresa_id, chave, quando):
    """XML da NFS-e no Dropbox, pasta NFSE da empresa (a mesma da captura). Falha vira None."""
    try:
        from utils import dropbox_sync
        emp = execute_query('SELECT nome_razao_social, numero_cliente FROM clientes WHERE id = %s',
                            (empresa_id,), fetch=True, fetch_one=True) or {}
        pasta = dropbox_sync._service.pasta_fiscal(emp.get('nome_razao_social') or str(empresa_id),
                                                   quando.year, quando.month, 'NFSE', emp.get('numero_cliente'))
        caminho = f'{pasta}/{chave}.xml'
        if dropbox_sync._service.upload_bytes(caminho, xml_nfse.encode('utf-8')):
            return caminho
        logger.warning('[nfse-emissao] Dropbox recusou o upload de %s', caminho)
    except Exception as exc:
        logger.warning('[nfse-emissao] falha ao arquivar a NFS-e %s: %s', chave, exc)
    return None


# --- cancelamento (emissor nacional) -------------------------------------------

class CancelamentoRecusado(Exception):
    """O Sefin recusou o pedido (ou a nota não pode ser cancelada por aqui)."""


def cancelar_nota(nota_id: int, c_motivo, x_motivo, usuario_id=None) -> dict:
    """Cancela uma NFS-e AUTORIZADA do emissor nacional: evento e101101 assinado com o certificado
    da empresa, nota marcada como cancelada, título a receber cancelado (se nada foi baixado),
    boleto em aberto cancelado na Efí, XML do evento guardado ao lado da nota no Dropbox.

    Levanta ``ValueError`` (motivo inválido), ``CancelamentoRecusado`` (o governo disse não) ou
    ``ADNError``/``SemCertificado`` (rede, certificado). Devolve a linha final da nota.
    """
    from utils.integrations.nfse_adn import client as adn, eventos as EV
    n = execute_query('SELECT * FROM nfse_emitidas WHERE id = %s', (nota_id,), fetch=True, fetch_one=True)
    if not n:
        raise CancelamentoRecusado('Nota não encontrada.')
    if n['situacao'] != 'autorizada':
        raise CancelamentoRecusado('Só nota autorizada pode ser cancelada.')
    via = n.get('emissor') or 'nacional'
    if via not in ('nacional', 'fiorilli'):
        raise CancelamentoRecusado('O cancelamento pela prefeitura de São Paulo ainda não está no sistema.')
    if not n.get('chave_acesso'):
        raise CancelamentoRecusado('A nota não tem chave de acesso.')
    x_motivo = EV.validar_motivo(c_motivo, x_motivo)

    cert = adn.resolver_certificado(n['empresa_id'])
    sess = adn.abrir_sessao(cert)
    x509, chave_priv, _ = sess.material
    amb = int(n['ambiente'] or 1)
    agora = agora_para_envio()                    # mesma folga do E0008 no dhEvento do cancelamento
    xml, pid = EV.xml_pedido_cancelamento(n['chave_acesso'], cert.cnpj, amb, int(c_motivo), x_motivo, agora)
    assinado = EV.assinar_pedido(xml, pid, chave_priv, x509)

    if via == 'fiorilli':
        from models.nfse_emissao import NfseConfig
        from utils.integrations.nfse_fiorilli import nacional as FIO
        cfg = NfseConfig.get(n['empresa_id']) or {}
        r = FIO.cancelar((cfg.get('ws_url') or '').strip(), cfg.get('inscricao_municipal'), assinado, pid)
    else:
        try:
            r = EV.registrar(sess, n['chave_acesso'], assinado, amb)
        except Exception:
            # Rede caiu depois do envio? Pergunta ao Sefin antes de dizer que falhou.
            r = EV.consultar(sess, n['chave_acesso'], amb)
            if not r.ok:
                raise
    bruto = json.dumps(r.bruto, ensure_ascii=False)
    if not r.ok:
        execute_query("UPDATE nfse_emitidas SET erro_ultimo = %s, atualizado_em = NOW() WHERE id = %s",
                      ('cancelamento: ' + _texto_erros(r.erros)[:1900], nota_id))
        raise CancelamentoRecusado(_texto_erros(r.erros))

    caminho = None
    if amb == 1:
        caminho = _arquivar(r.xml_evento, n['empresa_id'], n['chave_acesso'] + '-cancelamento', agora)
    execute_query(
        """UPDATE nfse_emitidas SET situacao = 'cancelada', cancelada_em = %s, cancelamento_motivo = %s,
                  cancelamento_protocolo = %s, erro_ultimo = NULL, atualizado_em = NOW()
            WHERE id = %s""",
        (agora.replace(tzinfo=None), f"{EV.MOTIVOS_CANCELAMENTO.get(int(c_motivo), '')}: {x_motivo}"[:255],
         (r.id_evento or '')[:80], nota_id))
    # raw_resposta fica com a resposta da AUTORIZAÇÃO: é de lá que o PDF da nota de teste sai
    # (em produção o XML está no Dropbox). O evento vai ao Dropbox em produção e ao log aqui.
    logger.info('[nfse-cancelamento] nota %s: evento %s registrado (%s)', nota_id, r.id_evento, r.dh_proc)

    efeitos = _efeitos_cancelamento(n, nota_id)
    efeitos['xml_evento_path'] = caminho
    linha = execute_query('SELECT * FROM nfse_emitidas WHERE id = %s', (nota_id,), fetch=True, fetch_one=True)
    linha['_efeitos'] = efeitos
    return linha


def _efeitos_cancelamento(n, nota_id) -> dict:
    """O que uma nota cancelada arrasta: o título a receber (se nada foi baixado) e o boleto em
    aberto. Vale tanto para o cancelamento feito aqui quanto para o descoberto no governo."""
    efeitos = {'titulo': None, 'boleto': None}
    if n.get('fin_titulo_id'):
        from models.fin_titulo import FinTitulo
        efeitos['titulo'] = 'cancelado' if FinTitulo.cancelar(n['fin_titulo_id']) else 'mantido (já tem baixa)'
    try:
        from models.fin_cobranca import FinBoleto, FinCobrancaConta
        b = FinBoleto.da_nota(nota_id)
        if b and b['situacao'] in ('new', 'waiting', 'unpaid'):
            efi, _c = FinCobrancaConta.cliente_efi(b['conta_cobranca_id'])
            efi.cancelar(b['charge_id'])
            FinBoleto.atualizar_situacao(b['id'], 'canceled')
            efeitos['boleto'] = 'cancelado na Efí'
        elif b:
            efeitos['boleto'] = f"mantido ({b['situacao']})"
    except Exception as exc:
        logger.warning('[nfse-cancelamento] boleto da nota %s não cancelado: %s', nota_id, exc)
        efeitos['boleto'] = f'NÃO cancelado: {exc}'
    return efeitos


# --- cancelamento feito FORA do sistema (portal do governo) ---------------------
def conferir_cancelamento(nota_id: int) -> dict:
    """Pergunta ao Sefin se a nota AUTORIZADA foi cancelada fora daqui (pelo portal do governo,
    por exemplo). Se foi, marca como cancelada com o motivo, a hora e o protocolo de lá e faz os
    mesmos efeitos do cancelamento feito aqui (título, boleto, XML do evento no Dropbox).
    Só lê: nenhum evento é enviado ao governo.

    Devolve {'resultado': 'cancelada' | 'vigente' | 'nao_se_aplica' | 'falha', 'mensagem', 'linha',
    'ja_estava': bool}. Levanta ``SemCertificado``/``ADNError`` só se nem a sessão abrir.
    """
    from utils.integrations.nfse_adn import client as adn, eventos as EV
    n = execute_query('SELECT * FROM nfse_emitidas WHERE id = %s', (nota_id,), fetch=True, fetch_one=True)
    if not n:
        return {'resultado': 'falha', 'mensagem': 'Nota não encontrada.', 'linha': None, 'ja_estava': False}
    if n['situacao'] == 'cancelada':
        return {'resultado': 'cancelada', 'mensagem': 'A nota já está cancelada aqui.', 'linha': n, 'ja_estava': True}
    if n['situacao'] != 'autorizada' or not n.get('chave_acesso') or (n.get('emissor') or 'nacional') != 'nacional':
        return {'resultado': 'nao_se_aplica', 'linha': n, 'ja_estava': False,
                'mensagem': 'Só nota autorizada pelo Emissor Nacional pode ser conferida no governo.'}
    sess = adn.abrir_sessao(adn.resolver_certificado(n['empresa_id']))
    return _conferir_com_sessao(n, sess)


def _conferir_com_sessao(n: dict, sess) -> dict:
    from utils.integrations.nfse_adn import eventos as EV
    nota_id, amb = n['id'], int(n['ambiente'] or 1)
    try:
        r = EV.consultar(sess, n['chave_acesso'], amb)
    except Exception as exc:
        return {'resultado': 'falha', 'mensagem': f'Não deu para falar com o governo: {exc}', 'linha': n, 'ja_estava': False}
    if not r.ok:
        sem_evento = r.http == 404 or (r.http == 200 and not (r.bruto or {}).get('eventos'))
        if sem_evento:
            return {'resultado': 'vigente', 'mensagem': 'O governo diz que a nota continua válida: não há cancelamento.',
                    'linha': n, 'ja_estava': False}
        return {'resultado': 'falha', 'mensagem': f'O governo não respondeu direito: {_texto_erros(r.erros)}',
                'linha': n, 'ja_estava': False}

    ev = EV.dados_do_evento(r.xml_evento)
    quando = ev['dh_proc'] or datetime.now(FUSO)
    if quando.tzinfo is None:
        quando = quando.replace(tzinfo=FUSO)
    quando = quando.astimezone(FUSO).replace(microsecond=0)
    va = (ev['ver_aplic'] or '').strip()
    origem = 'pelo portal do governo' if va.lower().startswith('emissorweb') else ('por outro sistema' + (f' ({va})' if va else ''))
    motivo = (f"{EV.MOTIVOS_CANCELAMENTO.get(ev['c_motivo'], 'Cancelamento')}: {ev['x_motivo']} "
              f"(cancelada {origem}, não por aqui)")[:255]
    caminho = _arquivar(r.xml_evento, n['empresa_id'], n['chave_acesso'] + '-cancelamento', quando) if amb == 1 else None
    execute_query(
        """UPDATE nfse_emitidas SET situacao = 'cancelada', cancelada_em = %s, cancelamento_motivo = %s,
                  cancelamento_protocolo = %s, erro_ultimo = NULL, atualizado_em = NOW()
            WHERE id = %s AND situacao = 'autorizada'""",
        (quando.replace(tzinfo=None), motivo, (r.id_evento or '')[:80], nota_id))
    logger.warning('[nfse-cancelamento] nota %s estava cancelada FORA do sistema (%s, %s): marcada aqui.',
                   nota_id, va or 'verAplic vazio', quando.isoformat())
    efeitos = _efeitos_cancelamento(n, nota_id)
    efeitos['xml_evento_path'] = caminho
    linha = execute_query('SELECT * FROM nfse_emitidas WHERE id = %s', (nota_id,), fetch=True, fetch_one=True)
    linha['_efeitos'] = efeitos
    return {'resultado': 'cancelada', 'linha': linha, 'ja_estava': False,
            'mensagem': f"Cancelada {origem} em {quando:%d/%m/%Y às %H:%M}. Motivo de lá: "
                        f"{EV.MOTIVOS_CANCELAMENTO.get(ev['c_motivo'], 'Cancelamento')}: {ev['x_motivo']}."}


def conferir_cancelamentos(empresa_ids=None, limite=300) -> dict:
    """Varre as notas AUTORIZADAS do Emissor Nacional e pergunta ao Sefin, uma a uma, se foram
    canceladas fora daqui. Roda no cron da captura de NFS-e e no botão "Conferir com o governo".
    Devolve {'conferidas', 'vigentes', 'canceladas': [resultado...], 'falhas': [(nota_id, mensagem)]}."""
    from utils.integrations.nfse_adn import client as adn
    sql = ("SELECT * FROM nfse_emitidas WHERE situacao = 'autorizada' AND chave_acesso IS NOT NULL "
           "AND COALESCE(emissor, 'nacional') = 'nacional'")
    params = []
    if empresa_ids:
        sql += f" AND empresa_id IN ({','.join(['%s'] * len(empresa_ids))})"
        params = [int(x) for x in empresa_ids]
    sql += ' ORDER BY empresa_id, id DESC LIMIT %s'
    params.append(int(limite))
    notas = execute_query(sql, tuple(params), fetch=True) or []
    r = {'conferidas': 0, 'vigentes': 0, 'canceladas': [], 'falhas': []}
    sessoes = {}
    for n in notas:
        eid = n['empresa_id']
        try:
            if eid not in sessoes:
                sessoes[eid] = adn.abrir_sessao(adn.resolver_certificado(eid))
            x = _conferir_com_sessao(n, sessoes[eid])
        except Exception as exc:
            logger.warning('[nfse-cancelamento] nota %s não conferida: %s', n['id'], exc)
            r['falhas'].append((n['id'], f'{exc.__class__.__name__}: {exc}'))
            continue
        r['conferidas'] += 1
        if x['resultado'] == 'cancelada':
            r['canceladas'].append(x)
        elif x['resultado'] == 'vigente':
            r['vigentes'] += 1
        else:
            r['falhas'].append((n['id'], x['mensagem']))
    return r


# --- prefeitura de São Paulo ---------------------------------------------------
def _enviar_sp(emitida_id, numero, p: Pedido, cfg, agora):
    from utils.integrations.nfse_sp import client as sp, rps as R
    from models.nfse_emissao import separar_logradouro
    sess = sp.abrir_sessao(p.empresa_id)
    versao = int(cfg.get('leiaute_sp') or 1)
    tipo_lgr, lgr = separar_logradouro(p.tomador_logradouro)
    rps = R.RPS(
        inscricao_prestador=_dig(cfg['inscricao_municipal']), serie=p.serie, numero=numero,
        data_emissao=agora.date(), valor_final=p.valor_servico, codigo_servico=p.cod_servico_sp,
        discriminacao=p.descricao,
        tomador=R.Tomador(documento=p.tomador_doc, nome=p.tomador_nome, tipo_logradouro=tipo_lgr, logradouro=lgr,
                          numero=p.tomador_numero, complemento=p.tomador_complemento, bairro=p.tomador_bairro,
                          cidade_ibge=p.tomador_ibge, uf=p.tomador_uf, cep=p.tomador_cep, email=p.tomador_email,
                          inscricao_municipal=p.tomador_im if p.tomador_ibge == '3550308' else ''),
        tributacao=cfg.get('tributacao_sp') or 'T', iss_retido=p.iss_retido,
        aliquota=(p.aliquota_iss / 100) if p.aliquota_iss else Decimal('0'),
        pis=p.ret_pis, cofins=p.ret_cofins, inss=p.ret_inss, ir=p.ret_irrf, csll=p.ret_csll,
        municipio_prestacao=p.loc_prestacao or '', nbs=p.cod_nbs or '999999999',
        c_loc_prestacao=p.loc_prestacao or '3550308', fin_nfse=p.fin_nfse, ind_final=p.ibscbs_ind_final,
        c_ind_op=p.ibscbs_cind_op, ind_dest=p.ibscbs_ind_dest, c_class_trib=p.ibscbs_cclasstrib,
    )
    ass = R.assinar_rps(rps, sess.chave_priv, versao)
    xml = R.xml_rps(rps, ass, versao)
    pedido = R.pedido_envio_rps(sess.cert.cnpj, xml, versao)
    execute_query('UPDATE nfse_emitidas SET dps_id = %s, xml_dps = %s WHERE id = %s',
                  (f'RPS{p.serie}{numero}'[:45], xml, emitida_id))

    ret = sp.chamar(sess, 'EnvioRPS', pedido, versao_schema=versao)
    bruto = json.dumps({'sucesso': ret.sucesso, 'erros': ret.erros, 'alertas': ret.alertas, 'xml': ret.xml},
                       ensure_ascii=False)
    if not ret.sucesso:
        execute_query(
            "UPDATE nfse_emitidas SET situacao = 'rejeitada', raw_resposta = %s, erro_ultimo = %s, "
            " tentativas = tentativas + 1, enviado_em = NOW(), atualizado_em = NOW() WHERE id = %s",
            (bruto, ' | '.join(f'{c}: {d}' for c, d in ret.erros)[:2000] or 'rejeitada sem código', emitida_id))
        return
    numero_nfe, cod_verif = None, None
    for el in ret.raiz.iter():
        t = el.tag.split('}')[-1]
        if t == 'NumeroNFe' and not numero_nfe:
            numero_nfe = (el.text or '').strip()
        elif t == 'CodigoVerificacao' and not cod_verif:
            cod_verif = (el.text or '').strip()
    execute_query(
        """UPDATE nfse_emitidas SET situacao = 'autorizada', numero_nfse = %s, chave_acesso = %s,
                  data_processamento = NOW(), xmotivo = %s, raw_resposta = %s, erro_ultimo = NULL,
                  valor_liquido = %s, tentativas = tentativas + 1,
                  enviado_em = NOW(), autorizada_em = NOW(), atualizado_em = NOW()
            WHERE id = %s""",
        (numero_nfe, cod_verif, '; '.join(f'{c} {d}' for c, d in ret.alertas)[:500] or None, bruto,
         p.valor_servico - p.total_retencoes, emitida_id))


_FORA_DA_FONTE = {'→': '->', '←': '<-', '↔': '<->', '⇒': '=>', '…': '...', '•': '-', '✓': 'OK', '✔': 'OK',
                  '−': '-', ' ': ' ', '–': '-', '—': '-', '“': '"', '”': '"', '‘': "'", '’': "'"}


def xml_para_pdf(xml: str) -> str:
    """O gerador do DANFSe (brazilfiscalreport) escreve com a fonte Helvetica, que só tem os caracteres do cp1252.
    Um "→" na descrição do serviço (nota 6 da Midas, 01/12/2026) derrubava o PDF inteiro. Aqui cada caractere que a
    fonte não tem vira o equivalente em texto simples (→ vira ->, … vira ...); o que não tem equivalente vira '?'.
    Só para montar o PDF: o XML guardado e o que vai ao Sefin não mudam."""
    import unicodedata
    out = []
    for ch in xml or '':
        try:
            ch.encode('cp1252')
            out.append(ch)
        except UnicodeEncodeError:
            if ch in _FORA_DA_FONTE:
                out.append(_FORA_DA_FONTE[ch]); continue
            base = unicodedata.normalize('NFKD', ch).encode('cp1252', 'ignore').decode('cp1252')
            out.append(base or '?')
    return ''.join(out)


def xml_nfse_da_linha(linha) -> str:
    """O XML da NFS-e autorizada: do Dropbox quando arquivado, senão do que o Sefin devolveu
    (``raw_resposta.nfseXmlGZipB64``) ou do retorno da prefeitura (``raw_resposta.xml``)."""
    raw = linha.get('raw_resposta')
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = {}
    raw = raw or {}
    if linha.get('xml_nfse_path'):
        try:
            from utils import dropbox_sync
            conteudo = dropbox_sync._service.download_file(linha['xml_nfse_path'])
            if conteudo:
                return conteudo.decode('utf-8') if isinstance(conteudo, bytes) else conteudo
        except Exception as exc:
            logger.warning('[nfse-emissao] não li %s no Dropbox: %s', linha['xml_nfse_path'], exc)
    if raw.get('nfseXmlGZipB64'):
        from utils.integrations.nfse_adn.emissao import desempacotar
        return desempacotar(raw['nfseXmlGZipB64'])
    return raw.get('xml') or ''
