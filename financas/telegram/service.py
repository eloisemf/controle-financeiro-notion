"""Serviço orquestrador do bot do Telegram integrado ao Notion."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
import logging
from pathlib import Path
import tempfile
from typing import Any

from financas.config import AppConfig
from financas.domain.billing import (
    CalculadoraFatura,
    adicionar_meses,
    competencia_ciclo_atual,
    formatar_mes_competencia,
    parse_mes_competencia,
)
from financas.domain.classification import ClassificadorCategoria
from financas.domain.models import formatar_brl, para_decimal
from financas.notion.client import NotionClient
from financas.notion.repositories import NotionRepositories
from financas.parsers.router import ExtratorDocumentosFinanceiros
from financas.services.ingestion import FaturaIngestionService
from financas.services.investments import InvestimentosService
from financas.services.ledger import LedgerMutationService
from financas.services.market_data import MarketDataService
from financas.telegram.client import TelegramClient, escapar_markdown
from financas.telegram import messages as msg_fmt
from financas.telegram.parsers import MensagemGastoParser
from financas.telegram.reports import TelegramReportBuilder

logger = logging.getLogger(__name__)


class TelegramBotService:
    """Orquestra o recebimento de mensagens, lançamento de gastos e disparo de resumos."""

    def __init__(
        self,
        config: AppConfig,
        client: NotionClient,
        telegram_client: TelegramClient | None = None,
        repos: NotionRepositories | None = None,
        market_data: MarketDataService | None = None,
        ledger: LedgerMutationService | None = None,
    ) -> None:
        if not config.telegram_bot_token:
            raise ValueError("TELEGRAM_BOT_TOKEN não configurado no .env.")

        self.config = config
        self._notion = client
        self._owns_telegram = telegram_client is None
        self._telegram = telegram_client or TelegramClient(
            token=config.telegram_bot_token,
            chat_id=config.telegram_chat_id,
        )
        self._repos = repos or NotionRepositories.from_client(client, config)
        self._calc = CalculadoraFatura()
        self._owns_market = market_data is None
        self._market = market_data or MarketDataService()
        self._invest_service = InvestimentosService(
            client=self._notion,
            config=self.config,
            market_data=self._market,
            investimentos_repo=self._repos.investimentos,
            meses_repo=self._repos.meses,
        )
        self._ledger = ledger or LedgerMutationService(
            repos=self._repos,
            calculadora=self._calc,
            invest_service=self._invest_service,
        )
        self._parser = MensagemGastoParser(
            conta_padrao="Santander Credito",
            classificador=ClassificadorCategoria(),
            calculadora=self._calc,
            cartoes=self.config.cartoes,
        )
        self._reporter = TelegramReportBuilder(
            client=self._notion,
            repos=self._repos,
            invest_service=self._invest_service,
        )

    def close(self) -> None:
        """Fecha clientes HTTP criados internamente pelo serviço."""
        if self._owns_telegram and hasattr(self._telegram, "close"):
            self._telegram.close()
        if self._owns_market and hasattr(self._market, "close"):
            self._market.close()

    def __enter__(self) -> TelegramBotService:
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.close()

    def processar_mensagens_pendentes(self, dry_run: bool = False) -> int:
        """Lê mensagens novas do Telegram, lança no Notion e responde ao usuário."""
        updates = self._telegram.obter_atualizacoes(timeout=0)
        if not updates:
            logger.info("Nenhuma mensagem pendente no Telegram.")
            return 0

        processadas = 0
        maior_update_id = 0
        callbacks_vistos: set[str] = set()
        comandos_vistos: set[tuple[str, str]] = set()
        grupos_mutacao_unica = {
            "/salario": "salario",
            "/receita": "salario",
            "/entrada": "salario",
            "/pagar_fatura": "pagar_fatura",
            "/pagarfatura": "pagar_fatura",
            "/pagar": "pagar_fatura",
            "/investir": "investir",
            "/investimento": "investir",
            "/aporte": "investir",
        }

        for up in updates:
            up_id = up.get("update_id", 0)
            if up_id > maior_update_id:
                maior_update_id = up_id

            try:
                # Tratamento de cliques em botões inline (callback_query)
                cb = up.get("callback_query")
                if cb:
                    cb_id = str(cb.get("id", ""))
                    cb_data = str(cb.get("data", ""))
                    cb_from = str(cb.get("from", {}).get("id", ""))
                    if not self.config.telegram_chat_id or cb_from == str(self.config.telegram_chat_id):
                        if cb_data and cb_data in callbacks_vistos:
                            logger.info("Callback duplicado ignorado no mesmo lote: %s", cb_data)
                            self._telegram.responder_callback_query(cb_id)
                            continue
                        if cb_data:
                            callbacks_vistos.add(cb_data)
                        self._tratar_callback(cb_id, cb_data, chat_id=cb_from or str(self.config.telegram_chat_id), dry_run=dry_run)
                        processadas += 1
                    continue

                msg = up.get("message", {})
                if not msg:
                    continue

                chat_id = str(msg.get("chat", {}).get("id", ""))
                # Segurança: só atende ao chat_id configurado do dono!
                if self.config.telegram_chat_id and chat_id != str(self.config.telegram_chat_id):
                    logger.warning("Mensagem ignorada de chat não autorizado: %s", chat_id)
                    continue

                texto = msg.get("text", "").strip()

                # 1. Comandos
                if texto.startswith("/"):
                    partes_cmd = texto.split(maxsplit=1)
                    cmd_token = partes_cmd[0].lower()
                    grupo_mut = grupos_mutacao_unica.get(cmd_token)
                    if grupo_mut is None and cmd_token == "/investimentos" and len(partes_cmd) > 1:
                        grupo_mut = "investir"
                    if grupo_mut is not None:
                        corpo_norm = " ".join(partes_cmd[1].lower().split()) if len(partes_cmd) > 1 else ""
                        chave_cmd = (grupo_mut, corpo_norm)
                        if chave_cmd in comandos_vistos:
                            logger.info("Comando duplicado ignorado no mesmo lote: %s", chave_cmd)
                            continue
                        comandos_vistos.add(chave_cmd)
                    self._tratar_comando(texto, chat_id, dry_run=dry_run)
                    processadas += 1
                    continue

                # 2. Documentos ou Fotos (Faturas / Extratos / Prints)
                if "photo" in msg or "document" in msg:
                    self._tratar_anexo(msg, chat_id, dry_run=dry_run)
                    processadas += 1
                    continue

                # 3. Gasto Manual em Texto
                if texto:
                    self._tratar_gasto_texto(texto, chat_id, dry_run=dry_run)
                    processadas += 1
            except Exception as exc:
                logger.error(
                    "Erro ao processar update_id=%s do Telegram: %s",
                    up_id,
                    exc,
                    exc_info=True,
                )

        # Confirma as mensagens processadas avançando o offset
        if maior_update_id > 0 and not dry_run:
            self._telegram.obter_atualizacoes(offset=maior_update_id + 1, timeout=0)

        return processadas

    def _obter_lista_categorias(self) -> list[str]:
        """Retorna a lista ordenada de categorias do Notion (ou fallback do JSON)."""
        try:
            cats_notion = list(self._repos.catalogo.categorias.keys())
            if cats_notion:
                return sorted(cats_notion)
        except Exception as exc:
            logger.debug("Fallback para categorias do parser: %s", exc)
        return self._parser.categorias_disponiveis()

    def _obter_lista_pessoas(self) -> list[str]:
        """Retorna a lista ordenada de pessoas cadastradas na tabela Pessoas do Notion."""
        try:
            if self._repos.pessoas is not None:
                nomes = list(self._repos.pessoas.pessoas_por_nome.keys())
                if nomes:
                    return sorted(nomes)
        except Exception as exc:
            logger.debug("Falha ao listar pessoas do Notion: %s", exc)
        return []

    def _tratar_comando(self, comando: str, chat_id: str, dry_run: bool = False) -> None:
        partes_cmd = comando.split()
        cmd = partes_cmd[0].lower()
        if cmd in ("/start", "/ajuda", "/help"):
            self._telegram.enviar_mensagem(msg_fmt.mensagem_ajuda(), chat_id=chat_id)

        elif cmd in ("/categorias", "/categoria", "/contas"):
            cats = self._obter_lista_categorias()
            self._telegram.enviar_mensagem(msg_fmt.mensagem_categorias(cats), chat_id=chat_id)

        elif cmd in ("/modelo", "/template"):
            self._telegram.enviar_mensagem(msg_fmt.mensagem_modelo(), chat_id=chat_id)

        elif cmd in ("/salario", "/receita", "/entrada"):
            self._tratar_salario(comando, chat_id, dry_run=dry_run)

        elif cmd in ("/pagar_fatura", "/pagarfatura", "/pagar"):
            self._tratar_pagar_fatura(comando, chat_id, dry_run=dry_run)

        elif cmd in ("/reembolso", "/recebi", "/pagou", "/pessoas"):
            self._tratar_reembolso(comando, chat_id, dry_run=dry_run)

        elif cmd in ("/investir", "/investimento", "/aporte"):
            self._tratar_aporte(comando, chat_id, dry_run=dry_run)

        elif cmd == "/investimentos" and len(partes_cmd) >= 2:
            self._tratar_aporte(comando, chat_id, dry_run=dry_run)

        elif cmd in ("/confirmar", "/confirmado", "/pago"):
            if len(partes_cmd) < 2:
                self._telegram.enviar_mensagem(
                    "💡 Informe o nome do gasto previsto. Exemplo:\n`/confirmar Aluguel` ou `/confirmar Internet`",
                    chat_id=chat_id,
                )
                return
            termo = comando.split(maxsplit=1)[1].strip()
            self._confirmar_previsto_por_termo(termo, chat_id, dry_run=dry_run)

        elif cmd == "/resumo":
            self._telegram.enviar_mensagem("⏳ Gerando resumo financeiro...", chat_id=chat_id)
            resumo = self._reporter.gerar_resumo_semanal()
            self._telegram.enviar_mensagem(resumo, chat_id=chat_id)

        elif cmd in ("/analise", "/insights"):
            self._telegram.enviar_mensagem("⏳ Analisando categorias, parcelas e poupança do ciclo...", chat_id=chat_id)
            analise = self._reporter.gerar_analise_mensal()
            self._telegram.enviar_mensagem(analise, chat_id=chat_id)

        elif cmd in ("/parcelas", "/parcelamentos"):
            relatorio_parc = self._reporter.gerar_relatorio_parcelas()
            self._telegram.enviar_mensagem(relatorio_parc, chat_id=chat_id)

        elif cmd == "/investimentos":
            self._telegram.enviar_mensagem("⏳ Buscando cotações de mercado (B3 e Tesouro)...", chat_id=chat_id)
            try:
                self._invest_service.atualizar_cotacoes_carteira(dry_run=dry_run)
            except Exception as e:
                logger.warning("Falha ao atualizar cotações: %s", e)
            resumo_inv = self._invest_service.obter_resumo_carteira()
            cdi_mes: Decimal | None = None
            try:
                cdi_mes = self._market.obter_cdi_mes_atual()
            except Exception as exc:
                logger.debug("Falha ao obter benchmark CDI: %s", exc)
            txt = msg_fmt.mensagem_painel_investimentos(
                patrimonio=resumo_inv.patrimonio_total,
                lucro=resumo_inv.lucro_total,
                total_ativos=resumo_inv.total_ativos,
                cdi_mes=cdi_mes,
            )
            self._telegram.enviar_mensagem(txt, chat_id=chat_id)

        else:
            self._telegram.enviar_mensagem(
                "❓ Comando não reconhecido. Digite /ajuda ou /categorias para ver as opções.",
                chat_id=chat_id,
            )

    def _tratar_callback(self, cb_id: str, data: str, chat_id: str, dry_run: bool = False) -> None:
        """Trata cliques em botões inline (confirmar gasto fixo ou excluir lançamento)."""
        if data.startswith("confirmar:"):
            page_id = data.split(":", maxsplit=1)[1]
            self._ledger.confirmar_previsto_por_id(page_id, dry_run=dry_run)
            self._telegram.responder_callback_query(cb_id, texto="Status alterado para Realizado!")
            self._telegram.enviar_mensagem(
                "✅ *Gasto Fixo Confirmado!*\nO status foi alterado para *Realizado* com sucesso no seu Notion.",
                chat_id=chat_id,
            )
        elif data.startswith("excluir:"):
            page_id = data.split(":", maxsplit=1)[1]
            self._ledger.excluir_lancamento(page_id, dry_run=dry_run)
            self._telegram.responder_callback_query(cb_id, texto="Lançamento excluído do Notion!")
            self._telegram.enviar_mensagem(
                "🗑️ *Lançamento Excluído!*\nA despesa foi movida para a lixeira do Notion com sucesso.",
                chat_id=chat_id,
            )
        elif data.startswith("sal:"):
            partes_sal = data.split(":")
            if len(partes_sal) == 3:
                _, centavos_str, mes_comp = partes_sal
                valor_sal = (Decimal(centavos_str) / Decimal("100")).quantize(Decimal("0.01"))
                self._registrar_salario(
                    valor=valor_sal,
                    conta="Santander Conta",
                    mes_competencia=mes_comp,
                    chat_id=chat_id,
                    dry_run=dry_run,
                )
                self._telegram.responder_callback_query(
                    cb_id, texto=f"Salário {formatar_brl(valor_sal)} registrado!"
                )
            else:
                self._telegram.responder_callback_query(cb_id)
        elif data.startswith("pf:"):
            partes_pf = data.split(":")
            if len(partes_pf) == 4:
                _, cartao, centavos_str, mes_comp = partes_pf
                valor_fatura = (Decimal(centavos_str) / Decimal("100")).quantize(Decimal("0.01"))
                self._registrar_pagamento_fatura(
                    cartao=cartao,
                    valor=valor_fatura,
                    mes_competencia=mes_comp,
                    conta_origem="Santander Conta",
                    chat_id=chat_id,
                    dry_run=dry_run,
                )
                self._telegram.responder_callback_query(
                    cb_id, texto=f"Pagamento de {cartao} registrado!"
                )
            else:
                self._telegram.responder_callback_query(cb_id)
        else:
            self._telegram.responder_callback_query(cb_id)

    def _confirmar_previsto_por_termo(self, termo: str, chat_id: str, dry_run: bool = False) -> None:
        """Localiza um gasto previsto pelo nome digitado e atualiza para Realizado."""
        confirmado = self._ledger.confirmar_previsto_por_termo(termo, dry_run=dry_run)
        if not confirmado:
            self._telegram.enviar_mensagem(
                f"⚠️ Não encontrei nenhum gasto pendente com status `Previsto` contendo '*{escapar_markdown(termo, dentro_entidade=True)}*'.",
                chat_id=chat_id,
            )
            return

        self._telegram.enviar_mensagem(
            msg_fmt.mensagem_gasto_confirmado(confirmado.descricao, confirmado.valor),
            chat_id=chat_id,
            reply_markup={"remove_keyboard": True},
        )

    def _tratar_reembolso(self, comando: str, chat_id: str, dry_run: bool = False) -> None:
        """Processa o comando `/reembolso Nome ; Valor [; Conta]` e registra `TipoTransacao.REEMBOLSO`."""
        pessoas_lista = self._obter_lista_pessoas()

        reembolso = self._parser.parse_reembolso(comando)
        if not reembolso:
            self._telegram.enviar_mensagem(
                msg_fmt.mensagem_instrucoes_reembolso(pessoas_lista), chat_id=chat_id
            )
            return

        nome_oficial = self._ledger.resolver_pessoa(reembolso.pessoa_informada)

        if not nome_oficial:
            self._telegram.enviar_mensagem(
                msg_fmt.mensagem_pessoa_nao_encontrada(reembolso.pessoa_informada, pessoas_lista),
                chat_id=chat_id,
            )
            return

        hoje = date.today()
        lancamento = self._parser.criar_lancamento_reembolso(
            reembolso=reembolso,
            nome_oficial_pessoa=nome_oficial,
            data_referencia=hoje,
        )

        resultado = self._ledger.registrar_reembolso(lancamento, dry_run=dry_run)
        self._telegram.enviar_mensagem(
            msg_fmt.mensagem_reembolso_registrado(lancamento, nome_oficial),
            chat_id=chat_id,
            reply_markup=msg_fmt.teclado_excluir(resultado.page_id),
        )

    def _tratar_aporte(self, comando: str, chat_id: str, dry_run: bool = False) -> None:
        """Processa `/investir Ativo ; Valor [; Conta] [; dd/mm]`, debita da conta e registra em Aportes."""
        if not self.config.databases.aportes or not self.config.databases.meus_investimentos:
            self._telegram.enviar_mensagem(
                "⚠️ O módulo de Investimentos não está configurado no `.env`.",
                chat_id=chat_id,
            )
            return

        aporte = self._parser.parse_aporte(comando)
        if not aporte:
            self._telegram.enviar_mensagem(msg_fmt.mensagem_instrucoes_aporte(), chat_id=chat_id)
            return

        ativo = self._invest_service.resolver_ativo(aporte.ativo_informado)
        if not ativo:
            self._telegram.enviar_mensagem(
                f"⚠️ Não encontrei o ativo `'{aporte.ativo_informado}'` em *Meus Investimentos*.\n"
                "Verifique o nome exato do ativo na sua carteira no Notion.",
                chat_id=chat_id,
            )
            return

        lancamento = self._parser.criar_lancamento_aporte(aporte, nome_oficial_ativo=ativo.nome)
        resultado = self._ledger.registrar_aporte(
            lancamento,
            ativo_id=ativo.id,
            ativo_nome=ativo.nome,
            quantidade=aporte.quantidade,
            dry_run=dry_run,
        )
        self._telegram.enviar_mensagem(
            msg_fmt.mensagem_aporte_registrado(lancamento, ativo.nome),
            chat_id=chat_id,
            reply_markup=msg_fmt.teclado_excluir(
                resultado.transacao_page_id, texto="🗑️ Desfazer Saída da Conta"
            ),
        )

    def _tratar_gasto_texto(self, texto: str, chat_id: str, dry_run: bool = False) -> None:
        gasto = self._parser.parse_mensagem(texto)
        if not gasto:
            self._telegram.enviar_mensagem(msg_fmt.mensagem_formato_gasto_invalido(), chat_id=chat_id)
            return

        # Tenta validar também no catálogo do Notion caso seja uma categoria nova criada lá
        if not gasto.categoria and gasto.categoria_informada:
            nome_oficial = self._ledger.resolver_categoria_no_catalogo(gasto.categoria_informada)
            if nome_oficial:
                gasto = gasto._replace(categoria=nome_oficial, incerto=False)

        if not gasto.categoria:
            self._telegram.enviar_mensagem(
                msg_fmt.mensagem_categoria_obrigatoria(
                    gasto.descricao, gasto.valor, gasto.categoria_informada
                ),
                chat_id=chat_id,
            )
            return

        lancamento = self._parser.criar_lancamento(gasto)
        bloco_comprometimento = ""
        if lancamento.eh_parcelado and lancamento.total_parcelas:
            try:
                bloco_comprometimento = self._reporter.gerar_comprometimento_futuro(
                    parcela_extra=lancamento.valor,
                    total_parcelas_extra=lancamento.total_parcelas,
                )
            except Exception as exc:
                logger.debug("Falha ao gerar comprometimento futuro: %s", exc)

        resultado = self._ledger.registrar_despesa(lancamento, dry_run=dry_run)
        self._telegram.enviar_mensagem(
            msg_fmt.mensagem_despesa_registrada(resultado, bloco_comprometimento),
            chat_id=chat_id,
            reply_markup=msg_fmt.teclado_excluir(resultado.page_id),
        )

    def _tratar_anexo(self, msg: dict[str, Any], chat_id: str, dry_run: bool = False) -> None:
        self._telegram.enviar_mensagem("📥 Recebi seu arquivo! Processando e conciliando...", chat_id=chat_id)

        file_id = ""
        nome_arquivo = "arquivo_telegram"

        if "photo" in msg:
            # Pega a foto com a maior resolução
            foto = msg["photo"][-1]
            file_id = foto.get("file_id", "")
            nome_arquivo = f"print_{foto.get('file_unique_id', 'img')}.jpg"
        elif "document" in msg:
            doc = msg["document"]
            file_id = doc.get("file_id", "")
            nome_arquivo = doc.get("file_name", "documento.pdf")

        if not file_id:
            self._telegram.enviar_mensagem("❌ Falha ao obter identificador do arquivo.", chat_id=chat_id)
            return

        with tempfile.TemporaryDirectory() as tmp_dir:
            caminho_local = Path(tmp_dir) / nome_arquivo
            try:
                self._telegram.baixar_arquivo(file_id, caminho_local)
                pessoas = self._repos.pessoas.listar_todas()
                extrator = ExtratorDocumentosFinanceiros(
                    gemini_api_key=self.config.gemini_api_key,
                    nome_titular=self.config.nome_titular,
                    pessoas=pessoas,
                )
                lancamentos = extrator.extrair_de_arquivo(caminho_local)
                ingest_servico = FaturaIngestionService(
                    client=self._notion,
                    config=self.config,
                    repos=self._repos,
                    pessoas_cadastradas=pessoas,
                )
                relatorio = ingest_servico.importar_lancamentos(lancamentos, dry_run=dry_run)
                self._telegram.enviar_mensagem(
                    msg_fmt.mensagem_importacao_concluida(relatorio), chat_id=chat_id
                )
            except Exception as exc:
                logger.error("Erro ao processar anexo do Telegram: %s", exc, exc_info=True)
                self._telegram.enviar_mensagem(
                    f"❌ Erro ao processar arquivo: {exc}",
                    chat_id=chat_id,
                    parse_mode=None,
                )

    def disparar_resumo_semanal(self, dry_run: bool = False) -> str:
        """Atualiza investimentos e dispara o resumo semanal no Telegram."""
        try:
            logger.info("Atualizando cotações semanais de investimentos...")
            self._invest_service.atualizar_cotacoes_carteira(dry_run=dry_run)
        except Exception as exc:
            logger.warning("Falha ao atualizar cotações de investimentos: %s", exc)

        logger.info("Gerando painel semanal%s...", " (dry-run)" if dry_run else " para o Telegram")
        resumo = self._reporter.gerar_resumo_semanal()
        if not dry_run:
            self._telegram.enviar_mensagem(resumo)
        return resumo

    def notificar(self, texto: str) -> None:
        """Envia uma mensagem direta de notificação para o chat do usuário."""
        if self.config.telegram_chat_id:
            self._telegram.enviar_mensagem(texto, chat_id=self.config.telegram_chat_id)
        else:
            self._telegram.enviar_mensagem(texto)

    def sincronizar_mes_vigente(
        self,
        data_referencia: date | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Sincroniza o checkbox `Mês Vigente?` na base Meses para o ciclo atual."""
        return self._repos.meses.sincronizar_mes_vigente(
            data_referencia=data_referencia,
            dry_run=dry_run,
        )

    def verificar_e_notificar_gastos_previstos(
        self,
        data_referencia: date | None = None,
        dry_run: bool = False,
    ) -> int:
        """Verifica se há gastos com status 'Previsto' com cobrança na data de hoje e pergunta ao usuário."""
        hoje = data_referencia or date.today()
        previstos = self._repos.transacoes.buscar_previstos_para_data(hoje)
        if not previstos:
            logger.info("Nenhum gasto previsto encontrado com vencimento em %s.", hoje.isoformat())
            return 0

        chat_id = self.config.telegram_chat_id
        if not chat_id:
            logger.warning("TELEGRAM_CHAT_ID não configurado. Não é possível enviar lembrete.")
            return 0

        teclado = msg_fmt.teclado_confirmar_previstos(previstos)

        for idx, item in enumerate(previstos):
            msg = msg_fmt.mensagem_lembrete_previsto(
                descricao=item["descricao"],
                valor=item["valor"],
                conta=item["conta"],
                data_ref=hoje,
            )
            if not dry_run:
                if idx == len(previstos) - 1:
                    self._telegram.enviar_mensagem(msg, chat_id=chat_id, reply_markup=teclado)
                else:
                    self._telegram.enviar_mensagem(msg, chat_id=chat_id)

        logger.info("Notificados %d gastos previstos para o chat %s.", len(previstos), chat_id)
        return len(previstos)

    def _tratar_salario(self, comando: str, chat_id: str, dry_run: bool = False) -> None:
        """Processa `/salario Valor [; Conta]` e registra `TipoTransacao.ENTRADA` no Notion."""
        corpo = comando.split(maxsplit=1)[1].strip() if len(comando.split(maxsplit=1)) > 1 else ""
        if not corpo:
            self._telegram.enviar_mensagem(msg_fmt.mensagem_instrucoes_salario(), chat_id=chat_id)
            return

        partes = [p.strip() for p in corpo.split(";") if p.strip()]
        try:
            valor = para_decimal(partes[0])
        except Exception:
            valor = None
        if not valor or valor <= 0:
            self._telegram.enviar_mensagem(
                "⚠️ Valor inválido. Exemplo: `/salario 5500` ou `/salario 5500,50`.",
                chat_id=chat_id,
            )
            return

        conta = "Santander Conta"
        if len(partes) > 1:
            conta_resolvida = self._parser.resolver_conta(partes[1])
            if conta_resolvida:
                conta = conta_resolvida

        hoje = date.today()
        if hoje.day >= 25:
            ano_comp, mes_comp_num = adicionar_meses(hoje.year, hoje.month, 1)
        else:
            ano_comp, mes_comp_num = hoje.year, hoje.month
        mes_competencia = formatar_mes_competencia(ano_comp, mes_comp_num)

        self._registrar_salario(
            valor=valor,
            conta=conta,
            mes_competencia=mes_competencia,
            chat_id=chat_id,
            dry_run=dry_run,
        )

    def _registrar_salario(
        self,
        valor: Decimal,
        conta: str,
        mes_competencia: str,
        chat_id: str,
        dry_run: bool = False,
    ) -> str:
        """Cria lançamento `TipoTransacao.ENTRADA` (Salário) no Notion e envia confirmação."""
        resultado = self._ledger.registrar_salario(
            valor=valor,
            conta=conta,
            mes_competencia=mes_competencia,
            dry_run=dry_run,
        )
        page_id = resultado.page_id

        self._telegram.enviar_mensagem(
            msg_fmt.mensagem_salario_registrado(valor, conta, mes_competencia),
            chat_id=chat_id,
            reply_markup=msg_fmt.teclado_excluir(page_id),
        )
        return page_id

    def _tratar_pagar_fatura(self, comando: str, chat_id: str, dry_run: bool = False) -> None:
        """Processa `/pagar_fatura Cartao ; Valor [; Conta Origem]`."""
        corpo = comando.split(maxsplit=1)[1].strip() if len(comando.split(maxsplit=1)) > 1 else ""
        partes = [p.strip() for p in corpo.split(";") if p.strip()]
        if len(partes) < 2:
            self._telegram.enviar_mensagem(msg_fmt.mensagem_instrucoes_pagar_fatura(), chat_id=chat_id)
            return

        cartao = self._parser.resolver_conta(partes[0])
        if not cartao:
            self._telegram.enviar_mensagem(
                f"⚠️ Cartão '{escapar_markdown(partes[0])}' não reconhecido. Use `santander`, `bradesco` ou `inter`.",
                chat_id=chat_id,
            )
            return

        try:
            valor = para_decimal(partes[1])
        except Exception:
            valor = None
        if not valor or valor <= 0:
            self._telegram.enviar_mensagem(
                "⚠️ Valor inválido. Exemplo: `/pagar_fatura santander ; 1469,23`.",
                chat_id=chat_id,
            )
            return

        conta_origem = "Santander Conta"
        mes_comp: str | None = None
        for parte in partes[2:]:
            try:
                parse_mes_competencia(parte)
                mes_comp = parte
                continue
            except ValueError:
                pass
            conta_resolvida = self._parser.resolver_conta(parte)
            if conta_resolvida:
                conta_origem = conta_resolvida

        if mes_comp is None:
            hoje = date.today()
            ano_ciclo, mes_ciclo = competencia_ciclo_atual(hoje)
            mes_comp = formatar_mes_competencia(ano_ciclo, mes_ciclo)

        self._registrar_pagamento_fatura(
            cartao=cartao,
            valor=valor,
            mes_competencia=mes_comp,
            conta_origem=conta_origem,
            chat_id=chat_id,
            dry_run=dry_run,
        )

    def _registrar_pagamento_fatura(
        self,
        cartao: str,
        valor: Decimal,
        mes_competencia: str,
        conta_origem: str,
        chat_id: str,
        dry_run: bool = False,
    ) -> str:
        """Cria lançamento `TipoTransacao.PAGAR_FATURA` debitando `conta_origem` e creditando `cartao`."""
        resultado = self._ledger.registrar_pagamento_fatura(
            cartao=cartao,
            valor=valor,
            mes_competencia=mes_competencia,
            conta_origem=conta_origem,
            dry_run=dry_run,
        )
        page_id = resultado.page_id

        self._telegram.enviar_mensagem(
            msg_fmt.mensagem_pagamento_fatura_registrado(
                cartao, valor, conta_origem, mes_competencia
            ),
            chat_id=chat_id,
            reply_markup=msg_fmt.teclado_excluir(page_id),
        )
        return page_id

    def notificar_lembrete_salario(
        self,
        data_referencia: date | None = None,
        dry_run: bool = False,
    ) -> bool:
        """Pergunta no dia 25 às 10h se o salário já caiu na conta."""
        hoje = data_referencia or date.today()
        chat_id = self.config.telegram_chat_id
        if not chat_id:
            logger.warning("TELEGRAM_CHAT_ID não configurado. Não é possível enviar lembrete de salário.")
            return False

        ano_comp, mes_comp_num = adicionar_meses(hoje.year, hoje.month, 1) if hoje.day >= 25 else (hoje.year, hoje.month)
        mes_comp = formatar_mes_competencia(ano_comp, mes_comp_num)

        sal_padrao = getattr(self.config, "salario_padrao", None)
        msg, teclado = msg_fmt.mensagem_lembrete_salario(mes_comp, sal_padrao)
        if not dry_run:
            if teclado is not None:
                self._telegram.enviar_mensagem(msg, chat_id=chat_id, reply_markup=teclado)
            else:
                self._telegram.enviar_mensagem(msg, chat_id=chat_id)
        logger.info("Lembrete de salário enviado para o chat %s.", chat_id)
        return True

    def notificar_lembrete_cartoes(
        self,
        data_referencia: date | None = None,
        dry_run: bool = False,
    ) -> int:
        """Pergunta no dia 25 à noite se os cartões de crédito já foram pagos, com botões inline."""
        hoje = data_referencia or date.today()
        chat_id = self.config.telegram_chat_id
        if not chat_id:
            logger.warning("TELEGRAM_CHAT_ID não configurado. Não é possível enviar lembrete de cartões.")
            return 0

        ano_ciclo, mes_ciclo = competencia_ciclo_atual(hoje)
        mes_comp = formatar_mes_competencia(ano_ciclo, mes_ciclo)
        resumo_mes = self._repos.meses.obter_resumo_mes(mes_comp)

        faturas_ativas: list[tuple[str, Decimal]] = []
        for nome_cartao, chave in (
            ("Santander Credito", "fatura_santander"),
            ("Bradesco Credito", "fatura_bradesco"),
            ("Inter Credito", "fatura_inter"),
        ):
            val = resumo_mes.get(chave, Decimal("0.00"))
            if val > 0:
                faturas_ativas.append((nome_cartao, val))

        msg, teclado = msg_fmt.mensagem_lembrete_cartoes(mes_comp, faturas_ativas)
        if not dry_run:
            if teclado is not None:
                self._telegram.enviar_mensagem(msg, chat_id=chat_id, reply_markup=teclado)
            else:
                self._telegram.enviar_mensagem(msg, chat_id=chat_id)
        if faturas_ativas:
            logger.info("Lembrete de pagamento de cartões enviado (%d faturas) para o chat %s.", len(faturas_ativas), chat_id)
        return len(faturas_ativas)
