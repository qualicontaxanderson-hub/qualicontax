"""Cancelar UMA cobrança inteira: o boleto no banco (Efí, Bradesco, Cora ou Sicredi) e o título a receber aqui.

07/12/2026 — Anderson: "Cancelei o contrato da Bruna Veterinario e não fez a opção de cancelar os boletos posteriores
nem perguntar". O encerramento do contrato de honorários passou a listar as cobranças emitidas para depois do fim e a
cancelar as que o Anderson marcar. A regra de cancelar é a mesma do botão "Cancelar" da tela de boletos
(routes/financeiro_cobranca.py: boleto_cancelar), que continua sendo o lugar de cancelar um boleto avulso.

Só título SEM nenhum centavo recebido se cancela (FinTitulo.cancelar). Boleto já pago não entra aqui: o título estaria
liquidado. Boleto já cancelado ou vencido no banco: só o título é cancelado.
"""
import logging

from models.fin_cobranca import FinBoleto, FinCobrancaConta
from models.fin_titulo import FinTitulo
from utils import bradesco_boletos, cora_boletos
from utils.integrations.bradesco.client import BradescoErro
from utils.integrations.cora.client import CoraErro
from utils.integrations.efi.client import EfiErro
# 07/12/2026: a integração do Sicredi ainda não foi publicada (utils/sicredi_boletos.py só existe no PC). Importar direto
# derrubava o "Cancelar as marcadas" do encerramento do contrato com ImportError. Enquanto não sobe, boleto Sicredi não existe.
try:
    from utils import sicredi_boletos
    from utils.integrations.sicredi.client import SicrediErro
except ImportError:
    sicredi_boletos = None

    class SicrediErro(Exception):
        pass

logger = logging.getLogger(__name__)

BOLETO_EM_ABERTO = ('new', 'waiting', 'unpaid')
BANCO_NOME = {'efi': 'Efí', 'bradesco': 'Bradesco', 'cora': 'Cora', 'sicredi': 'Sicredi'}
ERROS_BANCO = (EfiErro, BradescoErro, CoraErro, SicrediErro, ValueError)


def cancelar_no_banco(b):
    """Manda o banco cancelar o boleto ``b`` (linha de fin_boletos). Levanta ERROS_BANCO se o banco recusar."""
    if b['provedor'] == 'bradesco':
        bradesco_boletos.cancelar(b)
    elif b['provedor'] == 'cora':
        cora_boletos.cancelar(b)
    elif b['provedor'] == 'sicredi':
        if sicredi_boletos is None:
            raise ValueError('a integração do Sicredi não está instalada')
        sicredi_boletos.cancelar(b)
    else:
        efi, _ = FinCobrancaConta.cliente_efi(b['conta_cobranca_id'])
        efi.cancelar(b['charge_id'])


def cancelar_cobranca(titulo_id):
    """Cancela o boleto (se houver e estiver em aberto no banco) e o título.

    Devolve ``(ok, resumo)``: ``ok`` False quando o banco recusou (nada é mudado aqui) ou o título não podia ser
    cancelado (já tem recebimento). ``resumo`` é um dicionário para a Auditoria e para a mensagem da tela."""
    t = FinTitulo.get_by_id(titulo_id)
    if not t:
        return False, {'erro': 'título não encontrado'}
    if t['status'] != 'aberto' or (t.get('valor_baixado') or 0):
        return False, {'erro': 'o título não está em aberto sem recebimento (%s)' % t['status']}
    r = {'titulo_id': titulo_id, 'valor': str(t['valor']), 'competencia': str(t.get('competencia') or ''),
         'vencimento': str(t.get('vencimento') or ''), 'boleto_id': t.get('boleto_id'), 'banco': None, 'boleto': None}
    b = FinBoleto.get(t['boleto_id']) if t.get('boleto_id') else None
    if b:
        r['banco'] = BANCO_NOME.get(b['provedor'], b['provedor'])
        r['numero'] = FinBoleto.numero(b)
        if b['situacao'] in BOLETO_EM_ABERTO:
            try:
                cancelar_no_banco(b)
            except ERROS_BANCO as exc:
                logger.warning('[cobranca_cancelar] %s recusou cancelar o boleto %s: %s', r['banco'], b['id'], exc)
                r['erro'] = '%s não cancelou o boleto: %s' % (r['banco'], exc)
                return False, r
            FinBoleto.atualizar_situacao(b['id'], 'canceled')
            r['boleto'] = 'cancelado no banco'
        else:
            r['boleto'] = 'já estava %s no banco' % b['situacao']
    if not FinTitulo.cancelar(titulo_id):
        r['erro'] = 'o título não pôde ser cancelado'
        return False, r
    return True, r
