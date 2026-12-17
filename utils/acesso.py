# -*- coding: utf-8 -*-
"""Portão central de acesso — PERFIL e EMPRESA, negando por padrão.

POR QUE EXISTE (02/10/2026)
---------------------------
Antes de abrir o sistema à equipe, a auditoria achou 148 rotas que só
conferiam "está logado": o menu escondia o Financeiro de quem não tinha o
perfil, mas a URL digitada abria. A permissão estava certa onde havia
``@permission_required``; o defeito era depender de cada rota lembrar.

Este módulo roda ANTES de toda requisição (``app.before_request``) e decide
num lugar só, com duas regras pedidas pelo Anderson:

1. PERFIL FIEL — quem só tem Contábil entra só no Contábil. Toda rota tem de
   estar classificada: no ``MAPA`` abaixo ou pelo próprio decorador
   (``@permission_required`` / ``@admin_required`` deixam uma marca que o
   portão lê). Rota sem classificação é SÓ ADMIN — rota nova nasce fechada,
   nunca aberta. ``test_acesso_portao.py`` falha se aparecer uma.

2. EMPRESA RESERVADA — ``clientes.acesso_reservado = 1`` some para todo
   usuário que não é ADMIN, salvo quem está em ``cliente_acesso_excecao``
   para aquela empresa. O portão barra a URL com o id da empresa (ou de uma
   nota/CT-e/NFS-e/documento dela); as LISTAS usam ``empresas_ocultas()`` e
   ``sql_sem_ocultas()`` no ponto em que montam o WHERE.

ADMIN passa por tudo, como sempre passou (``has_permission`` já fazia assim).
"""
import logging

from flask import (abort, flash, g, has_request_context, jsonify, redirect,
                   request, url_for)
from flask_login import current_user

from utils.db_helper import execute_query, get_last_db_error

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Regra 1 — o que cada rota exige
# ---------------------------------------------------------------------------
# Valores possíveis:
#   'LOGIN'        qualquer usuário logado (tela inicial, CEP, município...)
#   'ADMIN'        só administrador
#   'codigo'       a permissão do catálogo (utils/permissions.py)
#   ('a', 'b')     QUALQUER uma delas (ex.: o XML serve a Entradas e Saídas;
#                  a rota confere a exata pelo tipo da nota)
#
# Só entram aqui as rotas cujo decorador NÃO diz o bastante (só login). As de
# @permission_required / @admin_required o portão lê da marca do decorador.

BLUEPRINTS_PUBLICOS = {
    'auth',          # login/logout
    'cadastro',      # formulário público por token (Q-Colabore)
    'senha',         # definir senha por token
    'programa',      # download do instalador por link de uso único
    'manuais',       # manuais de instalação
    'colabore_api',  # API de máquina (chave Bearer por funcionário)
    'robo_saidas',   # API de máquina do Q-Robô (chave do posto)
    'qrobo',         # Portal do Instalador — login e gate próprios
    'cobranca_webhook',  # aviso de pagamento da Efí (segredo aleatório na URL; os dados vêm de consulta nossa)
    'cobranca_publica',  # links do e-mail de cobrança ao cliente (código aleatório do boleto na URL)
    'assinatura',        # assinatura eletrônica do contrato de prestação (token do signatário na URL + código por e-mail)
    'proposta',          # aceite do orçamento pelo cliente (token na URL + código por e-mail; 21/11/2026)
    'acordo_assinatura', # assinatura do termo de acordo de dívida (token na URL + CPF + código por e-mail; 26/11/2026)
    'verifica',          # "Este e-mail é da Qualicontax?" — página do link de todo e-mail a cliente (código único na URL; 27/11/2026)
    'admissao',          # ficha de admissão pelo link da empresa, /a/<token> (token da empresa na URL; 16/12/2026)
}
ENDPOINTS_PUBLICOS = {'static', 'health'}

_FISCAL_NOTA = ('escrita_fiscal.conf_compras', 'escrita_fiscal.conf_saidas')

MAPA = {
    # --- comuns a todo usuário logado ---------------------------------------
    'dashboard.index':                 'LOGIN',
    'ver_como.trocar':                 'LOGIN',   # 20/11/2026: a própria rota só aceita o admin de verdade (g.admin_real)
    'meu_cadastro.index':              'LOGIN',   # cada um só os PRÓPRIOS dados (17/11/2026)
    'meu_cadastro.conta_usar':         'LOGIN',   # 18/11/2026: várias contas para receber; a pessoa escolhe a sua
    'meu_cadastro.conta_excluir':      'LOGIN',
    'dashboard.get_stats':             'LOGIN',
    'api.get_chart_data':              'LOGIN',
    'api.search_municipios':           'LOGIN',
    'api.search_clientes':             'LOGIN',   # a lista respeita a empresa reservada
    'clientes.buscar_cep':             'LOGIN',
    'clientes.consultar_cnpj':         'LOGIN',   # dado público da Receita, usado no cadastro
    # Atendimento (15/11/2026): todo usuário abre chamado e pede acesso. A ROTA confere que o
    # chamado é da pessoa (ou que é admin); situação, liberar e extras são @admin_required.
    'atendimento.index':               'LOGIN',
    'atendimento.chamado':             'LOGIN',
    'atendimento.novo':                'LOGIN',
    'atendimento.responder':           'LOGIN',
    'atendimento.avaliar':             'LOGIN',
    'atendimento.encerrar':            'LOGIN',
    'atendimento.print':               'LOGIN',
    'atendimento.telas':               'LOGIN',
    # Novidades (15/11/2026): todo usuário lê; escrever/publicar é @admin_required.
    'novidades.index':                 'LOGIN',
    'novidades.imagem':                'LOGIN',   # a rota confere se a pessoa pode ver o aviso
    'novidades.reagir':                'LOGIN',

    # --- Cadastros: clientes ------------------------------------------------
    'clientes.novo':                   'clientes.create',
    'clientes.api_documento_existe':   'clientes.create',  # CPF/CNPJ já cadastrado? (10/11/2026)
    'clientes.detalhes':               'clientes.index',
    'clientes.historico':              'clientes.index',
    'clientes.relatorio':              'clientes.index',   # PDF/Excel dos cartões da tela
    'clientes.socios_buscar_pf':       'clientes.index',
    'clientes.anp_detalhe':            'clientes.index',
    'clientes.cnpj_vigia_status':      'clientes.index',
    'clientes.editar':                 'clientes.edit',
    'clientes.abertura_cnpj':          'clientes.edit',   # 25/11/2026: "Saiu o CNPJ" da empresa em abertura (admin e Legalização)
    'clientes.salvar_campos':          'clientes.edit',   # tela única: o clique no valor grava (08/11/2026)
    'clientes.pessoa_por_cpf':         'clientes.edit',   # CPF do cônjuge: já tem cadastro? (17/11/2026)
    'clientes.inativar':               'clientes.inativar',
    'clientes.adicionar_grupo':        'clientes.edit',
    'clientes.remover_grupo':          'clientes.edit',
    'clientes.novo_endereco':          'clientes.edit',
    'clientes.editar_endereco':        'clientes.edit',
    'clientes.contato_cnpj_atualizar': 'clientes.edit',            # contato do CNPJ pela Receita (09/12/2026)            # Alterar endereço (09/12/2026)
    'clientes.excluir_endereco':       'clientes.excluir_itens',
    'clientes.ie_salvar':              'clientes.edit',            # inscrições estaduais (09/11/2026)
    'clientes.ie_isenta':              'clientes.edit',
    'clientes.ie_excluir':             'clientes.excluir_itens',
    'clientes.novo_contato':           'clientes.edit',
    'clientes.editar_contato':         'clientes.edit',
    'clientes.salvar_responsaveis':    'clientes.edit',
    # link dos responsáveis (06/11/2026): gerar = quem edita o cliente; responder = qualquer logado (o token diz a empresa,
    # e a rota só deixa escolher o próprio departamento)
    'clientes.responsaveis_convite_novo':    'clientes.edit',
    'clientes.responsaveis_convite':         'LOGIN',
    'clientes.responsaveis_convite_salvar':  'LOGIN',
    'clientes.excluir_contato':        'clientes.excluir_itens',
    'clientes.api_contato_por_celular': 'clientes.edit',   # reaproveitar contato pelo celular (05/11/2026)
    'clientes.api_contato_da_pessoa':  ('clientes.create', 'clientes.edit'),     # mesma pessoa em outras empresas (10/11/2026)
    'clientes.api_contato_sugerir':    ('clientes.create', 'clientes.edit'),     # nome do contato sugere quem já existe (11/11/2026)
    'clientes.api_complemento_tipos':      'clientes.index',  # botões do complemento do endereço (10/11/2026)
    'clientes.api_complemento_tipo_novo':  'clientes.edit',   # tipo novo de complemento, com quem criou
    'clientes.novo_socio':             'clientes.edit',
    'clientes.excluir_socio':          'clientes.excluir_itens',
    'clientes.saida_socio':            'clientes.edit',   # ex-sócio com data de saída
    'clientes.a_cadastrar':            'clientes.index',  # A CADASTRAR: empresa pendente (05/11/2026)
    'clientes.a_cadastrar_avulsos':    'clientes.index',  # A CADASTRAR: avulsos pendentes
    'clientes.socios_fila':            'clientes.index',  # A CADASTRAR: sócios pendentes (ex-"Sócios a cadastrar")
    'clientes.socios_fila_vincular':   'clientes.edit',
    'clientes.socios_fila_ignorar':    'clientes.edit',
    'clientes.novo_cadastro_adicional':    'clientes.edit',
    'clientes.excluir_cadastro_adicional': 'clientes.excluir_itens',
    'clientes.vincular_contador':      'clientes.edit',
    'clientes.desvincular_contador':   'clientes.edit',
    'clientes.certificado_buscar':     'clientes.edit',
    'clientes.certificado_vincular':   'clientes.edit',
    'clientes.anp_novo':               'clientes.edit',
    'clientes.anp_editar':             'clientes.edit',
    'clientes.anp_salvar':             'clientes.edit',
    'clientes.anp_importar_pdf':       'clientes.edit',
    'clientes.anp_excluir':            'clientes.excluir_itens',
    'clientes.cnpj_vigia_armar':       'clientes.edit',
    'clientes.cnpj_vigia_acao':        'clientes.edit',
    'clientes.delete':                 'clientes.delete',
    # ajudantes do formulário de cliente (07/10/2026) — sem esta linha caíam em
    # "só admin" e a equipe não conseguia criar grupo/ramo nem buscar sócio
    'clientes.cadastros_buscar':       ('clientes.create', 'clientes.edit'),
    'clientes.socios_da_receita':      ('clientes.create', 'clientes.edit'),
    'clientes.socios_da_raiz':         ('clientes.create', 'clientes.edit'),   # quadro da raiz (matriz/filiais)
    'clientes.proximo_numero_pf':      ('clientes.create', 'clientes.edit'),
    'clientes.ramo_rapido':            ('clientes.create', 'clientes.edit'),
    'clientes.caixa_opcoes':           'clientes.index',   # cartões da caixa de Grupo/Ramo da ficha (17/11/2026)
    'clientes.qualif_rapida':          ('clientes.create', 'clientes.edit'),   # nova qualificação do sócio (17/11/2026)
    'clientes.grupo_rapido':           ('clientes.create', 'clientes.edit', 'grupos.index'),
    'contabilidades.rapido':           ('clientes.create', 'clientes.edit'),  # "Novo escritório" no cadastro
    'adicionais.index':                'clientes.index',
    'adicionais.sync_dropbox_anp':     'clientes.edit',
    'documentos.download':             'clientes.index',
    'documentos.upload':               'clientes.edit',

    # --- Cadastros: grupos, ramos, municípios -------------------------------
    'grupos.detalhes':                 'grupos.index',
    'grupos.novo':                     'grupos.incluir',
    'grupos.editar':                   'grupos.alterar',
    'grupos.deletar':                  'grupos.excluir',
    'grupos.adicionar_cliente':        'grupos.alterar',
    'grupos.remover_cliente':          'grupos.alterar',
    'ramos_atividade.index':           'cadastros.tabelas',
    'ramos_atividade.detalhes':        'cadastros.tabelas',
    # DP › Admissões (16/12/2026): a ficha de admissão pelo link da empresa. Ver = abrir, ver documento, links;
    # Incluir = abrir ficha à mão, anexar, "não tem"; Alterar = corrigir, assumir, cobrar, registrar, reabrir, gerar link;
    # Excluir = cancelar ficha, tirar documento, desligar link. O módulo DP abre para quem tem o DP antigo OU esta tela.
    'modulos.dp':                      ('modulos.dp', 'dp.admissoes'),
    'dp_admissoes.index':              'dp.admissoes',
    'dp_admissoes.detalhe':            'dp.admissoes',
    'dp_admissoes.doc_ver':            'dp.admissoes',
    'dp_admissoes.links':              'dp.admissoes',
    'dp_admissoes.nova':               'dp.admissoes.incluir',
    'dp_admissoes.doc_dp':             'dp.admissoes.incluir',
    'dp_admissoes.naotem_dp':          'dp.admissoes.incluir',
    'dp_admissoes.salvar':             'dp.admissoes.alterar',
    'dp_admissoes.assumir':            'dp.admissoes.alterar',
    'dp_admissoes.cobrar':             'dp.admissoes.alterar',
    'dp_admissoes.registrar_adm':      'dp.admissoes.alterar',
    'dp_admissoes.reabrir':            'dp.admissoes.alterar',
    'dp_admissoes.link_gerar':         'dp.admissoes.alterar',
    'dp_admissoes.link_da_ficha':      'dp.admissoes.alterar',
    'dp_admissoes.cancelar':           'dp.admissoes.excluir',
    'dp_admissoes.doc_excluir':        'dp.admissoes.excluir',
    'dp_admissoes.link_desativar':     'dp.admissoes.excluir',
    'ramos_atividade.novo':            'cadastros.tabelas.incluir',
    'ramos_atividade.editar':          'cadastros.tabelas.alterar',
    'ramos_atividade.deletar':         'cadastros.tabelas.excluir',
    'ramos_atividade.adicionar_cliente': 'cadastros.tabelas.alterar',
    'ramos_atividade.remover_cliente': 'cadastros.tabelas.alterar',
    'municipios.index':                'cadastros.tabelas',
    'municipios.novo':                 'cadastros.tabelas.incluir',
    'municipios.editar':               'cadastros.tabelas.alterar',
    'municipios.deletar':              'cadastros.tabelas.excluir',
    'contratos.create':                'LOGIN',   # redireciona para financeiro.contrato_novo (06/11/2026)
    'contratos.list_contratos':        'LOGIN',   # redireciona para financeiro.contratos
    'processos.list_processos':        'processos.index',
    'processos.view':                  'processos.index',
    'processos.create':                'processos.incluir',

    # --- Captura manual na SEFAZ (gasta a cota do CNPJ) ----------------------
    'dfe.dfe_consultar':               'clientes.dfe_captura',
    'dfe.dfe_capturar':                'clientes.dfe_captura',
    'dfe.cte_consultar':               'clientes.dfe_captura',
    'dfe.cte_capturar':                'clientes.dfe_captura',
    'dfe.cte_buscar_nsu':              'clientes.dfe_captura',
    'dfe.dfe_seed_nsu':                'ADMIN',
    'dfe.cte_seed_nsu':                'ADMIN',
    'dfe.dfe_sched_status':            'ADMIN',

    # --- Infraestrutura -----------------------------------------------------
    'dropbox.dropbox_auth':            'ADMIN',
    'dropbox.dropbox_auth_url':        'ADMIN',
    'dropbox.dropbox_callback':        'ADMIN',
    'dropbox.dropbox_test':            'ADMIN',
    'configuracoes.colabore_baixar':   'ADMIN',
    'configuracoes.colabore_instalador_info': 'ADMIN',

    # --- Contábil -----------------------------------------------------------
    'contabil.criar_plano_contas':     'contabil.plano_contas.incluir',
    'contabil.ver_plano_contas':       'contabil.plano_contas',
    'contabil.nova_conta_plano':       'contabil.plano_contas.incluir',
    'contabil.excluir_conta_plano':    'contabil.plano_contas.excluir',
    'contabil.excluir_plano_contas':   'contabil.plano_contas.excluir',
    'contabil.template_csv_plano_contas': 'contabil.plano_contas',
    'contabil.importar_plano_contas':  'contabil.plano_contas.incluir',
    'contabil.nova_conciliacao':       'contabil.conciliacoes.incluir',
    'contabil.ver_conciliacao':        'contabil.conciliacoes',
    'contabil.extrato_conciliacao':    'contabil.conciliacoes',
    'contabil.contas_correntes':       'contabil.conciliacoes',
    'contabil.memorizacoes':           'contabil.conciliacoes',
    'contabil.nova_memorizacao':       'contabil.conciliacoes.incluir',
    'contabil.editar_memorizacao':     'contabil.conciliacoes.alterar',
    'contabil.excluir_memorizacao':    'contabil.conciliacoes.excluir',
    'contabil.api_cliente_grupos':     'contabil.conciliacoes',
    'contabil.importar_ofx':           'contabil.importar_ofx',
    'contabil.importar_pdf':           'contabil.importar_pdf',
    'contabil.confirmar_importacao_pdf': 'contabil.importar_pdf',
    'contabil.api_home_destaques':     'contabil.index',
    # Imposto de Renda PF (18/11/2026)
    'contabil.irpf':                   'contabil.irpf',
    'contabil.irpf_declaracao':        'contabil.irpf',
    'contabil.irpf_arquivo':           'contabil.irpf',
    'contabil.irpf_enviar':            'contabil.irpf.incluir',
    'contabil.irpf_vincular':          'contabil.irpf.alterar',
    'contabil.irpf_criar_avulso':      'contabil.irpf.alterar',
    'contabil.irpf_reler':             'contabil.irpf.alterar',
    'contabil.irpf_excluir':           'contabil.irpf.excluir',

    # --- Financeiro ---------------------------------------------------------
    'financeiro.recebimento_excluir':      'financeiro.recebimento.excluir',
    'financeiro.recebimento_excluir_lote': 'financeiro.recebimento.excluir',
    # Honorários (06/11/2026): a permissão nasce sem perfil — só admin até marcar em Perfis
    'financeiro.honorarios_relatorio':     'financeiro.honorarios',           # PDF de conferência da cobrança do mês (25/11/2026)
    'financeiro.honorarios':               'financeiro.honorarios',
    'financeiro.honorarios_json':          'financeiro.honorarios',
    'financeiro.honorarios_salvar':        'financeiro.honorarios.alterar',
    'financeiro.honorarios_encerrar':      'financeiro.honorarios.alterar',
    'financeiro.honorarios_reajuste':      'financeiro.honorarios.alterar',
    'financeiro.honorarios_reajuste_aplicar': 'financeiro.honorarios.alterar',
    'financeiro.honorarios_reajuste_desfazer': 'financeiro.honorarios.desfazer',
    'financeiro.honorarios_aprovar':       'financeiro.honorarios.aprovar',
    'financeiro.honorarios_reprovar':      'financeiro.honorarios.aprovar',
    'financeiro.honorarios_convite_novo':  'financeiro.honorarios.alterar',
    # quem cadastra honorários da empresa que cadastrou (Melke, Gabriel, Guilherme, Alessandra): nasce PENDENTE
    'financeiro.honorarios_cadastrar':     'financeiro.honorarios_cadastrar',
    'financeiro.honorarios_cadastrar_salvar': 'financeiro.honorarios_cadastrar',
    # o link de convite exige só login: é o token que diz a empresa e, se houver, a pessoa
    'financeiro.honorarios_convite':       'LOGIN',
    'financeiro.honorarios_convite_salvar': 'LOGIN',
    'financeiro.honorarios_sugestoes':     'LOGIN',   # a rota confere permissão ou convite da empresa
    # Lançamentos de serviço e comissões (06/11/2026): quem lança vê só o seu; aprovar/pagar/acordos = admin na rota
    'financeiro.lancamentos':              'financeiro.lancamentos',
    'financeiro.lancamento_novo':          'financeiro.lancamentos.incluir',
    'financeiro.lancamento_aprovar':       'financeiro.lancamentos.aprovar',
    'financeiro.lancamento_reprovar':      'financeiro.lancamentos.aprovar',
    'financeiro.lancamento_cancelar':      'financeiro.lancamentos.excluir',
    'financeiro.lancamento_editar':        'financeiro.lancamentos.incluir',
    'financeiro.lancamento_cliente_emails': 'financeiro.lancamentos.incluir',  # 25/11/2026: quem recebe a cobrança, na caixa do pedido (e os dados da janela de contato)
    'clientes.novo_contato':                ('financeiro.lancamentos.incluir', 'comercial.orcamentos.incluir'),   # 25/11/2026: também de dentro da caixa do orçamento
    'financeiro.comissoes_fechar':         'financeiro.lancamentos',
    'financeiro.fechamento_pagar':         'financeiro.lancamentos.aprovar',
    'financeiro.lancamento_minha_pix':     'financeiro.lancamentos',          # a própria chave Pix (17/11/2026)
    'financeiro.lancamento_cobranca':      'financeiro.lancamentos',          # a cobrança do que a pessoa lançou (18/11/2026)
    'financeiro.comissao_pedido':          'financeiro.lancamentos',          # quem pediu ou quem aprova (a rota confere)
    'financeiro.comissao_pedido_arquivo':  'financeiro.lancamentos',          # o mesmo pedido em PDF ou imagem (18/11/2026)
    'financeiro.carteira_cobranca':        'financeiro.lancamentos',          # boleto da mensalidade da carteira (a rota confere)
    'financeiro.fechamento_cancelar':      'financeiro.lancamentos',          # o próprio pedido, até ser pago (a rota confere)
    'financeiro.servico_comissao':         'financeiro.lancamentos.aprovar',
    'financeiro.indice_reajuste':           'financeiro.lancamentos.aprovar',   # índices de reajuste (25/11/2026); a rota só deixa o admin
    'financeiro.ramo_mensalidade':          'financeiro.lancamentos.aprovar',
    'financeiro.ramo_novo':                 'financeiro.lancamentos.aprovar',
    'financeiro.ramo_editar':               'financeiro.lancamentos.aprovar',   # lápis do cartão do ramo (25/11/2026)   # ramo novo pela aba SERVIÇOS, já com a mensalidade (25/11/2026)   # mensalidade sugerida por ramo (24/11/2026)  # e a rota só deixa o admin
    'financeiro.comissao_regras':          'financeiro.lancamentos.aprovar',  # endereço antigo: redireciona para SERVIÇOS
    'financeiro.servicos':                 'financeiro.lancamentos.aprovar',  # aba SERVIÇOS (20/11/2026): a rota só deixa o admin
    'financeiro.servico_novo':             'financeiro.lancamentos.aprovar',  # serviço novo pela aba SERVIÇOS; a rota só deixa o admin
    # Comercial › Orçamentos (21/11/2026)
    'comercial.orcamentos':                'comercial.orcamentos',
    'comercial.api_home':                  'modulos.comercial',             # números do início do Comercial
    'comercial.orcamento_janela':          'comercial.orcamentos',
    'comercial.orcamento_dados':           'comercial.orcamentos',
    'comercial.orcamento_pdf':             'comercial.orcamentos',
    'comercial.orcamento_nota':            'comercial.orcamentos',
    'comercial.orcamento_novo':            'comercial.orcamentos.incluir',
    'comercial.orcamento_pedir':           'comercial.orcamentos.incluir',
    'comercial.orcamento_enviar':          'comercial.orcamentos.incluir',
    'comercial.orcamento_cobrar':          'comercial.orcamentos.incluir',
    'comercial.orcamento_cancelar':        'comercial.orcamentos.incluir',   # a rota confere: dono ou quem aprova
    'comercial.orcamento_aprovar':         'comercial.orcamentos.aprovar',
    'comercial.orcamento_reprovar':        'comercial.orcamentos.aprovar',
    'financeiro.comissao_regra_pessoa':    'financeiro.lancamentos.aprovar',
    'financeiro.acordo_novo':              'financeiro.lancamentos',
    'financeiro.acordo_encerrar':          'financeiro.lancamentos',
    # Lote mensal (06/11/2026): só o Anderson emite o mensal — permissão sem perfil
    'financeiro.lote':                     'financeiro.lote',
    # Contrato de prestação: SÓ ADMIN — "pro ADMIN aparece todos, para os demais não aparece nada" (Anderson, 06/11/2026)
    'financeiro.contratos':                        'financeiro.contratos.montar',
    'financeiro.contrato_novo':                    'financeiro.contratos.montar',
    'financeiro.contrato_editar':                  'financeiro.contratos.montar',
    'financeiro.contrato_salvar':                  'financeiro.contratos.montar',
    'financeiro.contrato_ver':                     'financeiro.contratos.montar',
    'financeiro.contrato_pdf':                     'financeiro.contratos.montar',
    'financeiro.contratos_antigo':                 'LOGIN',   # /financeiro/contratos... -> /comercial/contratos... (24/11/2026)
    'financeiro.contrato_enviar':                  'financeiro.contratos.montar',
    'financeiro.contrato_cancelar':                'financeiro.contratos.montar',
    'financeiro.contrato_reabrir':                 'financeiro.contratos.montar',     # 30/11/2026: aguardando: quem montou; aprovado/enviado: ação ALTERAR
    'financeiro.contrato_pedir_aprovacao':          'financeiro.contratos.montar',     # 18/11/2026: equipe monta, vai para aprovação
    'financeiro.contrato_socios_iguais':            'financeiro.contratos.montar',     # aviso do contrato em grupo (22/11/2026)
    'financeiro.contrato_pessoas':                  'financeiro.contratos.montar',     # puxar quem assina do cadastro PF (22/11/2026)
    'financeiro.contrato_empresas':                 'financeiro.contratos.montar',     # outra empresa do contrato em grupo (26/11/2026)
    'financeiro.contrato_nota':                     'financeiro.contratos.montar',     # anotação na linha do tempo do contrato (23/11/2026)
    'financeiro.contrato_aprovar':                  'financeiro.lancamentos.aprovar',  # Anderson ou Alessandra
    'financeiro.contrato_reprovar':                 'financeiro.lancamentos.aprovar',
    # --- Comercial: PROPOSTAS DE SERVIÇOS (25/11/2026); 30/11/2026: caixa própria no perfil (comercial.propostas.*) ---
    'comercial.propostas':                          'comercial.propostas.incluir'  ,
    'comercial.proposta_novo':                      'comercial.propostas.incluir'  ,
    'comercial.proposta_editar':                    'comercial.propostas.incluir'  ,
    'comercial.proposta_salvar':                    'comercial.propostas.incluir'  ,
    'comercial.proposta_ver':                       'comercial.propostas.incluir'  ,
    'comercial.proposta_pdf':                       'comercial.propostas.incluir'  ,
    'comercial.proposta_nota':                      'comercial.propostas.incluir'  ,
    'comercial.proposta_pedir_aprovacao':           'comercial.propostas.incluir'  ,
    'comercial.proposta_enviar':                    'comercial.propostas.incluir'  ,
    'comercial.proposta_cancelar':                  'comercial.propostas.incluir'  ,
    'comercial.proposta_converter':                 'comercial.propostas.incluir'  ,
    'comercial.proposta_reabrir':                   'comercial.propostas.incluir',    # 30/11/2026: volta para rascunho (aguardando: quem montou; aprovada/disparada: ação ALTERAR)
    'comercial.proposta_aprovar':                   'financeiro.lancamentos.aprovar',
    'comercial.proposta_reprovar':                  'financeiro.lancamentos.aprovar',
    'financeiro.lote_emitir':              'financeiro.lote.incluir',
    'financeiro.lote_status':              'financeiro.lote',
    'financeiro.lote_conferir':            'financeiro.lote',             # 26/11/2026: quem recebe, antes de emitir
    'financeiro.lote_conferir_arquivo':    'financeiro.lote',             # 26/11/2026: a mesma lista em PDF/Excel
    'financeiro.lote_reabrir':             'financeiro.lote.reabrir',
    'financeiro.honorarios_escolha':       'financeiro.lote.incluir',    # 18/11/2026: banco/nota da empresa
    'financeiro.honorarios_alterar':       'financeiro.lote.incluir',    # 25/11/2026: vencimento/banco/valor das marcadas
    'financeiro.honorarios_banco_padrao':  'ADMIN',

    # --- Relatórios ---------------------------------------------------------
    'relatorios.processos_report':     'relatorios.processos',
    'relatorios.obrigacoes_report':    'relatorios.index',

    # --- Escrita Fiscal: Entradas (conf_compras) ----------------------------
    'escrita_fiscal.api_notas':                'escrita_fiscal.conf_compras',
    'escrita_fiscal.api_opcoes_filtros':       'escrita_fiscal.conf_compras',
    'escrita_fiscal.api_itens':                'escrita_fiscal.conf_compras',
    'escrita_fiscal.api_sugestao_produto':     'escrita_fiscal.conf_compras',
    'escrita_fiscal.api_vincular_produto':     'escrita_fiscal.conf_compras.alterar',
    'escrita_fiscal.api_vincular_todos':       'escrita_fiscal.conf_compras.alterar',
    'escrita_fiscal.api_por_emissor':          'escrita_fiscal.conf_compras',
    'escrita_fiscal.api_por_produto':          'escrita_fiscal.conf_compras',
    'escrita_fiscal.api_resumo_produtos':      'escrita_fiscal.conf_compras',
    'escrita_fiscal.importar_xml':             'escrita_fiscal.conf_compras.incluir',
    'escrita_fiscal.sync_dropbox':             'escrita_fiscal.conf_compras.incluir',
    'escrita_fiscal.api_importar_dropbox':        'escrita_fiscal.conf_compras.incluir',
    'escrita_fiscal.api_importar_dropbox_start':  'escrita_fiscal.conf_compras.incluir',
    'escrita_fiscal.api_importar_dropbox_status': 'escrita_fiscal.conf_compras',
    'escrita_fiscal.api_importar_dropbox_stop':   'escrita_fiscal.conf_compras.incluir',
    'escrita_fiscal.api_log_importacoes':      'escrita_fiscal.conf_compras',
    'escrita_fiscal.relatorio_entradas':       'escrita_fiscal.conf_compras',
    'escrita_fiscal.lote_xml_compras':         'escrita_fiscal.conf_compras.lote',
    'escrita_fiscal.lote_pdf_compras':         'escrita_fiscal.conf_compras.lote',
    'escrita_fiscal.api_historico':            'escrita_fiscal.index',
    'escrita_fiscal.nota_xml':                 _FISCAL_NOTA,
    'escrita_fiscal.nota_pdf':                 _FISCAL_NOTA,
    'escrita_fiscal.nota_capturar':            _FISCAL_NOTA,
    # a rota confere a exata pelo tipo da nota (Entradas ou Saídas)
    'escrita_fiscal.excluir_nfe':              ('escrita_fiscal.conf_compras.excluir', 'escrita_fiscal.conf_saidas.excluir'),
    'escrita_fiscal.excluir_lote':             'escrita_fiscal.conf_compras.excluir',
    'escrita_fiscal.api_horario_agendado':           'ADMIN',
    'escrita_fiscal.api_configurar_horario_agendado': 'ADMIN',
    'escrita_fiscal.api_executar_importacao_agendada': 'ADMIN',
    'escrita_fiscal.api_executar_agendada_status':   'ADMIN',

    # --- Escrita Fiscal: Saídas ---------------------------------------------
    'escrita_fiscal.api_notas_saidas':         'escrita_fiscal.conf_saidas',
    'escrita_fiscal.api_opcoes_filtros_saidas': 'escrita_fiscal.conf_saidas',
    'escrita_fiscal.api_por_destinatario':     'escrita_fiscal.conf_saidas',
    'escrita_fiscal.api_por_produto_saidas':   'escrita_fiscal.conf_saidas',
    'escrita_fiscal.relatorio_saidas':         'escrita_fiscal.conf_saidas',
    'escrita_fiscal.lote_xml_saidas':          'escrita_fiscal.conf_saidas.lote',
    'escrita_fiscal.lote_pdf_saidas':          'escrita_fiscal.conf_saidas.lote',
    'escrita_fiscal.excluir_lote_saidas':      'escrita_fiscal.conf_saidas.excluir',

    # --- Escrita Fiscal: CT-e -----------------------------------------------
    'escrita_fiscal.api_ctes':                 'escrita_fiscal.conf_cte',
    'escrita_fiscal.api_cte_nfes':             'escrita_fiscal.conf_cte',
    'escrita_fiscal.api_opcoes_filtros_cte':   'escrita_fiscal.conf_cte',
    'escrita_fiscal.cte_xml':                  'escrita_fiscal.conf_cte',
    'escrita_fiscal.cte_pdf':                  'escrita_fiscal.conf_cte',
    'escrita_fiscal.importar_cte_xml':         'escrita_fiscal.conf_cte.incluir',
    'escrita_fiscal.lote_xml_cte':             'escrita_fiscal.conf_cte.lote',
    'escrita_fiscal.lote_pdf_cte':             'escrita_fiscal.conf_cte.lote',
    'escrita_fiscal.relatorio_cte':            'escrita_fiscal.conf_cte',
    'escrita_fiscal.excluir_cte':              'escrita_fiscal.conf_cte.excluir',
    'escrita_fiscal.excluir_lote_cte':         'escrita_fiscal.conf_cte.excluir',

    # --- Escrita Fiscal: NFS-e ----------------------------------------------
    'escrita_fiscal.api_nfse':                 'escrita_fiscal.conf_nfse',
    'escrita_fiscal.api_nfse_detalhe':         'escrita_fiscal.conf_nfse',
    'escrita_fiscal.api_opcoes_filtros_nfse':  'escrita_fiscal.conf_nfse',
    'escrita_fiscal.nfse_xml':                 'escrita_fiscal.conf_nfse',
    'escrita_fiscal.nfse_pdf':                 'escrita_fiscal.conf_nfse',
    'escrita_fiscal.lote_xml_nfse':            'escrita_fiscal.conf_nfse.lote',
    'escrita_fiscal.lote_pdf_nfse':            'escrita_fiscal.conf_nfse.lote',
    'escrita_fiscal.relatorio_nfse':           'escrita_fiscal.conf_nfse',

    # --- Escrita Fiscal: produtos e memorizações ----------------------------
    'escrita_fiscal.api_produtos_catalogo':    'escrita_fiscal.produtos_catalogo',
    'escrita_fiscal.produtos_catalogo_salvar': ('escrita_fiscal.produtos_catalogo.incluir', 'escrita_fiscal.produtos_catalogo.alterar'),
    'escrita_fiscal.produtos_catalogo_excluir': 'escrita_fiscal.produtos_catalogo.excluir',
    'escrita_fiscal.categoria_criar':          'escrita_fiscal.produtos_catalogo.incluir',
    'escrita_fiscal.categoria_excluir':        'escrita_fiscal.produtos_catalogo.excluir',
    'escrita_fiscal.subcategoria_criar':       'escrita_fiscal.produtos_catalogo.incluir',
    'escrita_fiscal.subcategoria_excluir':     'escrita_fiscal.produtos_catalogo.excluir',
    'escrita_fiscal.memorizacoes_empresas':    'escrita_fiscal.memorizacoes',
    'escrita_fiscal.memorizacoes_editar':      'escrita_fiscal.memorizacoes.alterar',
    'escrita_fiscal.memorizacoes_excluir':     'escrita_fiscal.memorizacoes.excluir',

    # --- Ações por tela: Ver / Incluir / Alterar / Excluir (09/11/2026) ---------
    # Antes estas rotas valiam pela marca do decorador (a permissão de VER a tela)
    # ou eram só do admin. Agora cada uma pede a ação que faz; utils/permissions.py
    # diz o que cada código é. Excluir e irreversível nascem sem perfil.
    # configuracoes
    'configuracoes.caixa_entrada_renomear': 'configuracoes.caixa_entrada.alterar',
    # contabilidades
    'contabilidades.index': 'cadastros.tabelas',
    'contabilidades.salvar': ('cadastros.tabelas.incluir', 'cadastros.tabelas.alterar'),
    'contabilidades.situacao': 'cadastros.tabelas.alterar',
    # escrita_fiscal
    'escrita_fiscal.emissao_nfse_liberar': 'escrita_fiscal.nfse_matriz.liberar',
    'escrita_fiscal.emissao_nfse_salvar': 'escrita_fiscal.nfse_matriz.alterar',
    'escrita_fiscal.emissao_nfse_serie': 'escrita_fiscal.nfse_matriz.alterar',
    'escrita_fiscal.memorizacoes_clone_aplicar': 'escrita_fiscal.memorizacoes.incluir',
    'escrita_fiscal.memorizacoes_clone_preview': 'escrita_fiscal.memorizacoes.incluir',
    'escrita_fiscal.memorizacoes_conjunto_desvincular_aplicar': 'escrita_fiscal.memorizacoes.excluir',
    'escrita_fiscal.memorizacoes_conjunto_desvincular_preview': 'escrita_fiscal.memorizacoes.excluir',
    'escrita_fiscal.memorizacoes_conjunto_incluir_aplicar': 'escrita_fiscal.memorizacoes.incluir',
    'escrita_fiscal.memorizacoes_conjunto_incluir_preview': 'escrita_fiscal.memorizacoes.incluir',
    'escrita_fiscal.memorizacoes_conjunto_nomear': 'escrita_fiscal.memorizacoes.alterar',
    'escrita_fiscal.nfse_emitidas_conferir': 'escrita_fiscal.nfse_emitir.alterar',
    'escrita_fiscal.nfse_emitir_post': 'escrita_fiscal.nfse_emitir.incluir',
    'escrita_fiscal.nfse_nota_cancelar': 'escrita_fiscal.nfse_emitir.excluir',
    'escrita_fiscal.nfse_nota_conferir': 'escrita_fiscal.nfse_emitir.alterar',
    'escrita_fiscal.nfse_nova': 'escrita_fiscal.nfse_emitir.incluir',
    'escrita_fiscal.nfse_tomadores_salvar': 'escrita_fiscal.nfse_emitir.alterar',
    'escrita_fiscal.q_robo_gerar': 'escrita_fiscal.q_robo.gerar',
    'escrita_fiscal.q_robo_maquina': 'escrita_fiscal.q_robo.alterar',
    'escrita_fiscal.q_robo_resolver': ('escrita_fiscal.q_robo.revelar', 'escrita_fiscal.q_robo.gerar'),
    'escrita_fiscal.q_robo_revelar': 'escrita_fiscal.q_robo.revelar',
    'escrita_fiscal.status_sefaz': 'escrita_fiscal.status_sefaz',
    'escrita_fiscal.status_sefaz_captura': 'escrita_fiscal.status_sefaz.captura',
    'escrita_fiscal.status_sefaz_empresa_log': 'escrita_fiscal.status_sefaz',
    # financeiro
    'financeiro.boleto_cancelar': 'financeiro.cobranca.excluir',
    # 17/11/2026: quem chega na janela da cobrança (Títulos a receber) pode mandar o e-mail, para os
    # contatos ou para qualquer outro endereço — Anderson: "quem tiver acesso para chegar até aqui pode enviar"
    'financeiro.boleto_enviar_email': ('financeiro.titulos', 'financeiro.cobranca.alterar'),
    'financeiro.boleto_sincronizar': 'financeiro.cobranca.alterar',
    'financeiro.boleto_vencimento': 'financeiro.cobranca.alterar',
    'financeiro.boleto_marcar_pago': 'financeiro.cobranca.alterar',
    'financeiro.boleto_reemitir': 'financeiro.cobranca.incluir',
    # 17/11/2026: cobrança do GRUPO (rede) de uma vez — janela abre com Títulos; e-mail idem; reemitir em lote = incluir boleto
    'financeiro.grupo_cobranca_email': ('financeiro.titulos', 'financeiro.cobranca.alterar'),
    'financeiro.grupo_reemitir': 'financeiro.cobranca.incluir',
    'financeiro.vincular_pagamento': 'financeiro.cobranca.vincular',
    'financeiro.vincular_gravar': 'financeiro.cobranca.vincular',
    'financeiro.vincular_achar': 'financeiro.cobranca.vincular',
    'financeiro.categoria_alternar': 'financeiro.categorias.alterar',
    'financeiro.categoria_editar': 'financeiro.categorias.alterar',
    'financeiro.categoria_nova': 'financeiro.categorias.incluir',
    'financeiro.categoria_nova_inline': 'financeiro.categorias.incluir',
    'financeiro.categoria_renomear': 'financeiro.categorias.alterar',
    'financeiro.centro_alternar': 'financeiro.categorias.alterar',
    'financeiro.centro_editar': 'financeiro.categorias.alterar',
    'financeiro.centro_novo': 'financeiro.categorias.incluir',
    'financeiro.cobranca_alternar': 'financeiro.cobranca.contas',
    'financeiro.cobranca_salvar': 'financeiro.cobranca.contas',
    'financeiro.cobranca_testar': 'financeiro.cobranca.contas',
    'financeiro.ligar_cobranca': 'financeiro.cobranca.contas',
    'financeiro.testar_cobranca_da_conta': 'financeiro.cobranca.contas',
    'financeiro.puxar_extrato_da_conta': 'financeiro.cobranca.contas',
    'financeiro.cobranca_visivel_na_conta': 'financeiro.cobranca.contas',
    'financeiro.cobranca_testar_email': 'financeiro.cobranca.contas',
    'financeiro.conta_alternar': 'financeiro.contas.alterar',
    'financeiro.conta_nova': 'financeiro.contas.incluir',
    'financeiro.contas': ('financeiro.contas', 'financeiro.extrato', 'financeiro.cobranca'),
    'financeiro.empresa_atualizar': 'financeiro.empresas.alterar',
    'financeiro.empresa_marcar': 'financeiro.empresas.alterar',
    'financeiro.extrato_apagar_periodo': 'financeiro.extrato.excluir',
    'financeiro.extrato_classificar': 'financeiro.extrato.alterar',
    'financeiro.extrato_confirmar': 'financeiro.extrato.alterar',
    'financeiro.extrato_confirmar_todos': 'financeiro.extrato.alterar',
    'financeiro.extrato_importar': 'financeiro.extrato.incluir',
    'financeiro.extrato_lote': 'financeiro.extrato.alterar',
    'financeiro.extrato_lote_titulos': 'financeiro.extrato.alterar',
    'financeiro.extrato_memorizacao_alternar': 'financeiro.extrato.alterar',
    'financeiro.extrato_regra_editar': 'financeiro.extrato.alterar',
    'financeiro.extrato_regra_retroagir': 'financeiro.extrato.alterar',
    'financeiro.extrato_transferencias_aprovar': 'financeiro.extrato.transferencias',
    'financeiro.extrato_transferencias_aprovar_lado': 'financeiro.extrato.transferencias',
    'financeiro.extrato_transferencias_liberar': 'financeiro.extrato.transferencias',
    'financeiro.extrato_transferencias_negar': 'financeiro.extrato.transferencias',
    'financeiro.fluxo_saldo': 'financeiro.fluxo.alterar',
    'financeiro.nota_boleto': 'financeiro.cobranca.incluir',
    'financeiro.nota_cancelar': 'financeiro.notas.excluir',
    'financeiro.nota_emitir': 'financeiro.notas.incluir',
    'financeiro.nota_nova': 'financeiro.notas.incluir',
    'financeiro.notas_config': 'financeiro.notas.configurar',
    'financeiro.notas_serie': 'financeiro.notas.configurar',
    'financeiro.notas_servico': 'financeiro.notas.configurar',
    'financeiro.notas_servico_json': 'financeiro.notas.incluir',
    'financeiro.pendencia_resolver': 'financeiro.extrato.alterar',
    'financeiro.pendencia_fora': 'financeiro.extrato.alterar',      # 21/11/2026: "Não é do grupo"
    'financeiro.programacao_atualizar': 'financeiro.programacoes.alterar',
    'financeiro.programacao_nova': 'financeiro.programacoes.incluir',
    'financeiro.programacoes_gerar': 'financeiro.programacoes.gerar',
    'financeiro.titulo_baixar': 'financeiro.titulos.alterar',
    'financeiro.titulo_cancelar': 'financeiro.titulos.excluir',
    'financeiro.titulo_excluir': 'financeiro.titulos.excluir',
    'financeiro.titulo_perdido': 'financeiro.titulos.excluir',
    'financeiro.titulo_perdido_voltar': 'financeiro.titulos.excluir',
    'financeiro.baixa_desfazer': 'financeiro.titulos.excluir',
    'financeiro.duplicidade': 'financeiro.titulos',
    'financeiro.titulo_cobranca_texto': 'financeiro.titulos',      # 02/12/2026: texto da cobrança com os honorários escolhidos
    'financeiro.duplicidade_devolver': 'financeiro.cobranca.vincular',
    'financeiro.duplicidade_devolver_desfazer': 'financeiro.cobranca.vincular',
    'financeiro.acdiv_novo': 'financeiro.cobranca.vincular',
    'financeiro.acdiv_criar': 'financeiro.cobranca.vincular',
    'financeiro.acdiv_previa_pdf': 'financeiro.cobranca.vincular',
    'financeiro.acdiv_janela': 'financeiro.titulos',
    'financeiro.acdiv_termo_pdf': 'financeiro.titulos',
    'financeiro.acdiv_ativar': 'financeiro.cobranca.vincular',
    'financeiro.acdiv_cancelar': 'financeiro.cobranca.vincular',
    'financeiro.acdiv_anotar': 'financeiro.cobranca.vincular',
    'financeiro.acdiv_boleto': 'financeiro.cobranca.vincular',
    'financeiro.acdiv_enviar': 'financeiro.cobranca.vincular',
    'financeiro.titulo_novo': 'financeiro.titulos.incluir',
    # grupos
    'grupos.desativar': 'grupos.excluir',
    'grupos.incluir_empresa': 'grupos.alterar',
    'grupos.mover_empresa': 'grupos.alterar',
    'grupos.reativar': 'grupos.alterar',
    'grupos.renomear': 'grupos.alterar',
}


def regra_da_rota(endpoint, view):
    """O que a rota exige: do MAPA, senão da marca do decorador, senão None.

    None = rota não classificada → o portão trata como SÓ ADMIN.
    """
    if endpoint in MAPA:
        return MAPA[endpoint]
    marca = getattr(view, '_acesso', None)
    if marca:
        tipo, codigo = marca
        if tipo == 'perm':
            return codigo
        if tipo == 'admin':
            return 'ADMIN'
    return None


def pode_rota(endpoint):
    """Para os TEMPLATES: o portão deixaria este usuário abrir a rota?

    Mesma regra do portão — esconder o botão e barrar a URL não podem
    discordar (foi a discordância que abriu as 148 rotas)."""
    from flask import current_app
    if not current_user.is_authenticated:
        return False
    if current_user.is_admin():
        return True
    if endpoint in ENDPOINTS_PUBLICOS or endpoint.split('.', 1)[0] in BLUEPRINTS_PUBLICOS:
        return True
    return _atende(regra_da_rota(endpoint, current_app.view_functions.get(endpoint)))


def pode_rota_de(usuario, endpoint):
    """pode_rota para OUTRA pessoa (18/11/2026 — o admin "vendo como" o funcionário em Lançamentos confere o que
    ele consegue abrir). Mesma regra do portão, com as permissões da pessoa."""
    from flask import current_app
    if usuario.is_admin():
        return True
    if endpoint in ENDPOINTS_PUBLICOS or endpoint.split('.', 1)[0] in BLUEPRINTS_PUBLICOS:
        return True
    regra = regra_da_rota(endpoint, current_app.view_functions.get(endpoint))
    if regra == 'LOGIN':
        return True
    if regra == 'ADMIN' or regra is None:
        return False
    if isinstance(regra, tuple):
        return any(usuario.has_permission(c) for c in regra)
    return usuario.has_permission(regra)


def _atende(regra):
    if regra == 'LOGIN':
        return True
    if regra == 'ADMIN' or regra is None:
        return current_user.is_admin()
    if isinstance(regra, tuple):
        return any(current_user.has_permission(c) for c in regra)
    return current_user.has_permission(regra)


def _quer_json():
    return (request.is_json or '/api/' in request.path
            or request.accept_mimetypes.best == 'application/json'
            or request.headers.get('X-Requested-With') == 'XMLHttpRequest')


def _negar(msg, status=403):
    if _quer_json():
        return jsonify({'error': msg, 'acesso_negado': True}), status
    flash(msg, 'danger')
    destino = url_for('dashboard.index')
    # Negar o próprio dashboard (não acontece: é 'LOGIN') daria laço.
    if request.endpoint == 'dashboard.index':
        abort(status)
    return redirect(destino)


# ---------------------------------------------------------------------------
# Regra 2 — empresa reservada
# ---------------------------------------------------------------------------
class AcessoIndisponivel(Exception):
    """O banco não respondeu quem pode ver o quê. Falha FECHADA."""


# Telas de CADASTRO onde a empresa reservada continua visível (09/11/2026). Anderson: "o
# Acesso ao Cadastro todos podem ter, só o Fiscal, Contábil, Financeiro e outros que não
# terão". Aqui a reserva não esconde a empresa; no resto do sistema (Fiscal, Contábil,
# Financeiro, DP, notas, downloads, Q-Robô, histórico, certificado) ela segue escondida.
# Rota nova de cadastro NÃO entra sozinha: fica fechada até ser posta aqui (nega por padrão).
RESERVA_VISIVEL_NO_CADASTRO = frozenset({
    'clientes.index', 'clientes.relatorio', 'clientes.detalhes', 'clientes.salvar_campos',
    'clientes.editar', 'clientes.avulsos', 'clientes.converter_avulso', 'clientes.inativar', 'clientes.abertura_cnpj',
    'clientes.novo_endereco', 'clientes.editar_endereco', 'clientes.excluir_endereco', 'clientes.salvar_responsaveis', 'clientes.contato_cnpj_atualizar',
    'clientes.ie_salvar', 'clientes.ie_isenta', 'clientes.ie_excluir',
    'clientes.responsaveis_convite_novo', 'clientes.novo_contato', 'clientes.editar_contato',
    'clientes.excluir_contato', 'clientes.api_contato_por_celular', 'clientes.api_contato_da_pessoa', 'clientes.api_contato_sugerir',
    'clientes.novo_cadastro_adicional', 'clientes.excluir_cadastro_adicional',
    'clientes.socios_buscar_pf', 'clientes.novo_socio', 'clientes.saida_socio', 'clientes.excluir_socio',
    'clientes.vincular_contador', 'clientes.desvincular_contador', 'clientes.cadastros_buscar',
    'clientes.socios_da_raiz', 'clientes.socios_da_receita', 'clientes.a_cadastrar',
    'clientes.a_cadastrar_avulsos', 'clientes.socios_fila', 'clientes.socios_fila_vincular',
    'clientes.socios_fila_ignorar', 'clientes.adicionar_grupo', 'clientes.remover_grupo',
    'clientes.anp_importar_pdf', 'clientes.anp_salvar', 'clientes.anp_detalhe', 'clientes.anp_editar',
    'clientes.anp_excluir', 'clientes.anp_novo',
    'grupos.index', 'grupos.novo', 'grupos.detalhes', 'grupos.editar', 'grupos.adicionar_cliente',
    'grupos.remover_cliente', 'grupos.buscar_empresas', 'grupos.incluir_empresa', 'grupos.mover_empresa',
    'grupos.renomear',
})


def empresa_reservada_para_mim(cliente_id):
    """True se a empresa é reservada e o usuário NÃO é admin nem exceção — vale em
    QUALQUER tela, inclusive nas de cadastro. A ficha usa para esconder Financeiro,
    certificado, notas recebidas, acompanhamento e histórico."""
    try:
        return int(cliente_id) in _ocultas_reais()
    except (TypeError, ValueError):
        return False


def empresas_ocultas():
    """frozenset dos cliente_id que o usuário da requisição NÃO pode ver NESTA tela.
    Nas telas de cadastro (RESERVA_VISIVEL_NO_CADASTRO) a reserva não esconde nada."""
    if has_request_context() and request.endpoint in RESERVA_VISIVEL_NO_CADASTRO:
        return frozenset()
    return _ocultas_reais()


def _ocultas_reais():
    """frozenset dos cliente_id reservados que o usuário da requisição não vê.

    Vazio para admin, para quem não está logado (as rotas públicas não listam
    empresas e as outras o portão já mandou para o login) e fora de requisição
    (cron, scripts). Calculado uma vez por requisição.
    """
    if not has_request_context():
        return frozenset()
    if 'acesso_ocultas' in g:
        return g.acesso_ocultas
    if not current_user.is_authenticated or current_user.is_admin():
        g.acesso_ocultas = frozenset()
        return g.acesso_ocultas
    rows = execute_query(
        "SELECT c.id FROM clientes c "
        " WHERE c.acesso_reservado = 1 "
        "   AND NOT EXISTS (SELECT 1 FROM cliente_acesso_excecao e "
        "                    WHERE e.cliente_id = c.id AND e.usuario_id = %s)",
        (current_user.id,), fetch=True)
    if rows is None:
        erro = (get_last_db_error() or '').lower()
        # Antes da migração rodar não existe empresa reservada: nada a ocultar.
        if 'acesso_reservado' in erro or 'cliente_acesso_excecao' in erro:
            logger.warning('[acesso] migração add_acesso_reservado ainda não aplicada.')
            g.acesso_ocultas = frozenset()
            return g.acesso_ocultas
        raise AcessoIndisponivel(erro)
    g.acesso_ocultas = frozenset(int(r['id']) for r in rows)
    return g.acesso_ocultas


def pode_ver_empresa(cliente_id):
    try:
        cid = int(cliente_id)
    except (TypeError, ValueError):
        return True     # sem empresa definida: não há o que ocultar
    return cid not in empresas_ocultas()


def sql_sem_ocultas(coluna, params):
    """Cláusula ``coluna NOT IN (...)`` com os ids ocultos, ou None.

    EMPILHA os params no ponto da chamada (mesma convenção do _clausula_in do
    fiscal). Linha com a coluna NULL também sai — documento sem empresa
    definida não é mostrado a quem tem empresa oculta (o vincular_orfas dá a
    empresa a ele em até 10 min e ele reaparece).
    """
    ocultas = empresas_ocultas()
    if not ocultas:
        return None
    ids = sorted(ocultas)
    params.extend(ids)
    return f"{coluna} NOT IN ({', '.join(['%s'] * len(ids))})"


def filtrar_lista(linhas, chave='id'):
    """Tira das linhas (dicts) as empresas ocultas. Para listas já carregadas."""
    ocultas = empresas_ocultas()
    if not ocultas:
        return linhas
    return [r for r in linhas if r.get(chave) not in ocultas]


# De qual empresa é o id que está na URL. Por NOME do argumento quando o nome
# já diz (nfe_id é sempre nota), por ENDPOINT quando o nome é genérico ('id').
# None = o próprio valor já é o cliente_id.
_EMPRESA_POR_ARG = {
    'cliente_id': None,
    'nfe_id':  'SELECT cliente_id FROM nfe_importacoes WHERE id = %s',
    'cte_id':  'SELECT cliente_id FROM cte_documentos WHERE id = %s',
    'nfse_id': 'SELECT empresa_id AS cliente_id FROM nfse_capturadas WHERE id = %s',
}
_EMPRESA_POR_ENDPOINT = {
    'clientes.detalhes':             ('id', None),
    'clientes.editar':               ('id', None),
    'clientes.abertura_cnpj':        ('id', None),
    'clientes.salvar_campos':        ('id', None),
    'clientes.contato_cnpj_atualizar': ('id', None),
    'clientes.salvar_responsaveis':  ('id', None),
    'clientes.responsaveis_convite_novo': ('id', None),
    'clientes.inativar':             ('id', None),
    'clientes.delete':               ('id', None),
    'clientes.historico':            ('id', None),
    'clientes.converter_avulso':     ('id', None),
    'clientes.certificado_buscar':   ('id', None),
    'clientes.certificado_vincular': ('id', None),
    'clientes.excluir_endereco':     ('id', 'SELECT cliente_id FROM enderecos_clientes WHERE id = %s'),
    'clientes.editar_endereco':      ('id', 'SELECT cliente_id FROM enderecos_clientes WHERE id = %s'),
    'clientes.ie_salvar':            ('id', None),
    'clientes.ie_isenta':            ('id', None),
    'clientes.ie_excluir':           ('id', None),
    'clientes.excluir_contato':      ('id', 'SELECT cliente_id FROM contatos_clientes WHERE id = %s'),
    'clientes.editar_contato':       ('id', 'SELECT cliente_id FROM contatos_clientes WHERE id = %s'),
    'clientes.excluir_socio':        ('id', 'SELECT cliente_id FROM socios_clientes WHERE id = %s'),
    'clientes.saida_socio':          ('id', 'SELECT cliente_id FROM socios_clientes WHERE id = %s'),
    'clientes.excluir_cadastro_adicional':
        ('id', 'SELECT cliente_id FROM cadastros_adicionais_clientes WHERE id = %s'),
    'documentos.download':           ('id', 'SELECT cliente_id FROM documentos WHERE id = %s'),
    'processos.view':                ('id', 'SELECT cliente_id FROM processos WHERE id = %s'),
    'dfe.dfe_consultar':             ('id', None),
    'dfe.dfe_capturar':              ('id', None),
    'dfe.dfe_seed_nsu':              ('id', None),
    'dfe.cte_consultar':             ('id', None),
    'dfe.cte_capturar':              ('id', None),
    'dfe.cte_seed_nsu':              ('id', None),
    'dfe.cte_buscar_nsu':            ('id', None),
    'escrita_fiscal.memorizacoes_empresas':
        ('vid', 'SELECT cliente_id FROM nfe_produto_vinculo WHERE id = %s'),
    'escrita_fiscal.memorizacoes_editar':
        ('vid', 'SELECT cliente_id FROM nfe_produto_vinculo WHERE id = %s'),
    'escrita_fiscal.memorizacoes_excluir':
        ('vid', 'SELECT cliente_id FROM nfe_produto_vinculo WHERE id = %s'),
}


def empresas_da_url(endpoint, view_args):
    """Lista de cliente_id que a URL toca (pode ser vazia)."""
    achados = []
    pares = []
    for nome, valor in (view_args or {}).items():
        if nome in _EMPRESA_POR_ARG:
            pares.append((_EMPRESA_POR_ARG[nome], valor))
    if endpoint in _EMPRESA_POR_ENDPOINT:
        nome, sql = _EMPRESA_POR_ENDPOINT[endpoint]
        if nome in (view_args or {}):
            pares.append((sql, view_args[nome]))
    for sql, valor in pares:
        if sql is None:
            achados.append(valor)
            continue
        r = execute_query(sql, (valor,), fetch=True, fetch_one=True)
        if r and r.get('cliente_id') is not None:
            achados.append(r['cliente_id'])
    return achados


def empresas_do_pedido():
    """``cliente_id`` vindo na query string, no formulário ou no corpo JSON.

    Rede de segurança para as rotas que recebem a empresa FORA da URL
    (``?cliente_id=`` dos filtros do Fiscal, o formulário do grupo...). O
    Financeiro fica de fora: lá ``cliente_id`` não existe e as empresas são as
    do escritório.
    """
    valores = list(request.args.getlist('cliente_id'))
    if request.method != 'GET':
        valores += request.form.getlist('cliente_id')
        valores += request.form.getlist('cliente_ids')
        corpo = request.get_json(silent=True) if request.is_json else None
        if isinstance(corpo, dict):
            if corpo.get('cliente_id') is not None:
                valores.append(corpo['cliente_id'])
            if isinstance(corpo.get('cliente_ids'), list):
                valores += corpo['cliente_ids']
    return [v for v in valores if str(v).strip().isdigit()]


# ---------------------------------------------------------------------------
# O portão
# ---------------------------------------------------------------------------
def portao():
    """before_request: None segue; qualquer outra coisa é a resposta."""
    from flask import current_app
    endpoint = request.endpoint
    if endpoint is None:                       # 404/405: o Flask responde
        return None
    if endpoint in ENDPOINTS_PUBLICOS or endpoint.split('.', 1)[0] in BLUEPRINTS_PUBLICOS:
        return None
    if not current_user.is_authenticated:
        if _quer_json():
            return jsonify({'error': 'Sessão expirada. Faça login de novo.'}), 401
        flash('Por favor, faça login para acessar esta página.', 'warning')
        return redirect(url_for('auth.login', next=request.full_path))
    if current_user.is_admin():
        return None

    view = current_app.view_functions.get(endpoint)
    regra = regra_da_rota(endpoint, view)
    if regra is None:
        logger.warning('[acesso] rota SEM classificação negada a não-admin: %s', endpoint)
    if not _atende(regra):
        logger.info('[acesso] negado perfil: user=%s endpoint=%s regra=%s',
                    current_user.id, endpoint, regra)
        return _negar('Você não tem permissão para acessar esta página.')

    try:
        tocadas = empresas_da_url(endpoint, request.view_args)
        if not endpoint.startswith('financeiro.'):
            tocadas += empresas_do_pedido()
        for cid in tocadas:
            if not pode_ver_empresa(cid):
                logger.info('[acesso] negado empresa reservada: user=%s endpoint=%s cliente=%s',
                            current_user.id, endpoint, cid)
                # 404, não 403: não confirma que a empresa existe.
                return _negar('Registro não encontrado.', status=404)
    except AcessoIndisponivel:
        logger.exception('[acesso] não consegui conferir empresa reservada')
        return _negar('Não consegui conferir suas permissões agora. Tente de novo.', status=503)
    return None


# ---------------------------------------------------------------------------
# Reserva da empresa — leitura e gravação (aba "Acesso" da ficha, só admin)
# ---------------------------------------------------------------------------
def dados_reserva(cliente_id):
    """Estado da reserva para a aba Acesso: marcada? quem é exceção? quem pode
    virar exceção (funcionário ativo que não é admin — admin já vê tudo)."""
    cli = execute_query(
        "SELECT acesso_reservado FROM clientes WHERE id = %s",
        (cliente_id,), fetch=True, fetch_one=True)
    if cli is None:
        return None                        # migração ausente ou cliente sumiu
    excecoes = {r['usuario_id'] for r in (execute_query(
        "SELECT usuario_id FROM cliente_acesso_excecao WHERE cliente_id = %s",
        (cliente_id,), fetch=True) or [])}
    usuarios = execute_query(
        "SELECT id, nome, login FROM usuarios "
        " WHERE situacao = 'ATIVO' AND tipo_usuario <> 'ADMIN' "
        "   AND COALESCE(classe_conta, 'FUNCIONARIO') <> 'CLIENTE' "
        " ORDER BY nome", fetch=True) or []
    return {'reservado': bool(cli.get('acesso_reservado')),
            'excecoes': excecoes, 'usuarios': usuarios}


def salvar_reserva(cliente_id, reservado, usuario_ids):
    """Grava a marca e SUBSTITUI a lista de exceções. Devolve (antes, depois)
    para a auditoria. Exceção só vale enquanto a empresa está reservada, mas é
    guardada mesmo desmarcada: remarcar não obriga a escolher todo mundo de novo.
    """
    antes = dados_reserva(cliente_id) or {'reservado': False, 'excecoes': set()}
    validos = {u['id'] for u in antes.get('usuarios', [])}
    if reservado:
        novos = {int(u) for u in usuario_ids if str(u).isdigit() and int(u) in validos}
    else:
        # Desmarcada, a tela desabilita a lista e o navegador não a envia:
        # mantém as exceções como estão para a próxima vez que reservar.
        novos = set(antes['excecoes'])

    execute_query("UPDATE clientes SET acesso_reservado = %s WHERE id = %s",
                  (1 if reservado else 0, cliente_id), fetch=False)
    sai = antes['excecoes'] - novos
    entra = novos - antes['excecoes']
    for uid in sai:
        execute_query("DELETE FROM cliente_acesso_excecao WHERE cliente_id = %s AND usuario_id = %s",
                      (cliente_id, uid), fetch=False)
    autor = getattr(current_user, 'id', None) if has_request_context() else None
    for uid in entra:
        execute_query("INSERT IGNORE INTO cliente_acesso_excecao (cliente_id, usuario_id, criado_por) "
                      "VALUES (%s, %s, %s)", (cliente_id, uid, autor), fetch=False)
    return ({'reservado': antes['reservado'], 'excecoes': sorted(antes['excecoes'])},
            {'reservado': bool(reservado), 'excecoes': sorted(novos)})


# ---------------------------------------------------------------------------
# Quem vê esta empresa, por departamento (09/11/2026)
# ---------------------------------------------------------------------------
# Anderson (09/11/2026): "queria que me mostrasse quem tem acesso... Cadastro, Fiscal,
# Financeiro... Só para eu ter a garantia que não estão tendo acesso ao fiscal de uma ou
# outra empresa". A resposta junta as DUAS regras do portão: o perfil (o que a pessoa abre)
# e a reserva (se esta empresa aparece para ela). Mesma fonte de verdade do portão:
# perfil_permissoes + catálogo, reserva + exceção. Nada é inventado aqui.
DEPARTAMENTOS = [
    ('Cadastros', 'Cadastro', 'fa-address-card'),
    ('Escrita Fiscal', 'Fiscal', 'fa-file-invoice'),
    ('Contábil', 'Contábil', 'fa-book'),
    ('Financeiro', 'Financeiro', 'fa-coins'),
    ('Comercial', 'Comercial', 'fa-handshake'),
    ('DP / Legalização', 'DP e Legalização', 'fa-briefcase'),
    ('Processos', 'Processos', 'fa-list-check'),
    ('Relatórios', 'Relatórios', 'fa-chart-column'),
    ('Q-Robô', 'Q-Robô', 'fa-robot'),
    ('Configurações', 'Configurações', 'fa-gear'),
]


def quem_ve_empresa(cliente_id):
    """Uma linha por usuário ativo da equipe (admins primeiro): vê a empresa? e, se vê,
    em quais departamentos e com quais permissões. None se a migração da reserva faltar."""
    from utils.permissions import PERMISSION_CATALOG
    reserva = dados_reserva(cliente_id)
    if reserva is None:
        return None
    usuarios = execute_query(
        "SELECT u.id, u.nome, u.login, u.tipo_usuario FROM usuarios u "
        " WHERE u.situacao = 'ATIVO' AND COALESCE(u.classe_conta, 'FUNCIONARIO') <> 'CLIENTE' "
        " ORDER BY (u.tipo_usuario = 'ADMIN') DESC, u.nome", fetch=True) or []
    perms, perfis = {}, {}
    for r in execute_query(
            "SELECT up.usuario_id, pa.nome AS perfil, pp.permissao_codigo "
            "  FROM usuario_perfis up JOIN perfis_acesso pa ON pa.id = up.perfil_id "
            "  LEFT JOIN perfil_permissoes pp ON pp.perfil_id = pa.id "
            " WHERE pa.situacao = 'ATIVO'", fetch=True) or []:
        perfis.setdefault(r['usuario_id'], set()).add(r['perfil'])
        if r.get('permissao_codigo'):
            perms.setdefault(r['usuario_id'], set()).add(r['permissao_codigo'])
    # Extras do Atendimento (15/11/2026): tela liberada só para a pessoa também conta.
    for r in execute_query("SELECT usuario_id, permissao_codigo FROM usuario_permissoes_extra",
                           fetch=True) or []:
        perms.setdefault(r['usuario_id'], set()).add(r['permissao_codigo'])
        perfis.setdefault(r['usuario_id'], set()).add('Extras')
    out = []
    for u in usuarios:
        admin = u['tipo_usuario'] == 'ADMIN'
        ve = admin or not reserva['reservado'] or u['id'] in reserva['excecoes']
        meus = perms.get(u['id'], set())
        deps = []
        for grupo, rotulo, ico in DEPARTAMENTOS:
            cat = PERMISSION_CATALOG.get(grupo, {})
            tem = sorted((cat[c] for c in cat if c in meus), key=str.lower)
            tem_dep = admin or bool(tem)
            # Reservada (09/11/2026): o Cadastro continua aberto; o resto só para exceção.
            deps.append({'rotulo': rotulo, 'ico': ico, 'tem': tem_dep,
                         'aberto': tem_dep and (ve or grupo == 'Cadastros'),
                         'permissoes': ['tudo (administrador)'] if admin else tem})
        so_cadastro = not ve and deps[0]['aberto']
        out.append({'id': u['id'], 'nome': u['nome'], 'login': u['login'], 'admin': admin, 'so_cadastro': so_cadastro,
                    've': ve, 'excecao': u['id'] in reserva['excecoes'],
                    'perfis': sorted(perfis.get(u['id'], set())), 'deps': deps,
                    'sem_perfil': not admin and not meus})
    return out
