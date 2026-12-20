"""Testes unitários do módulo `LedgerMutationService` e integração via seam com Telegram."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
import unittest
from unittest.mock import MagicMock, call

from financas.domain.models import (
    LancamentoTransacao,
    Recorrencia,
    StatusTransacao,
    TipoTransacao,
)
from financas.services.ledger import (
    LedgerMutationService,
    ResultadoAporte,
    ResultadoConfirmacao,
    ResultadoDespesa,
    ResultadoLancamentoSimples,
)
from financas.telegram.service import TelegramBotService


class TestLedgerMutationService(unittest.TestCase):
    """Cobre invariantes de gravação do ledger fora do adaptador de transporte."""

    def setUp(self) -> None:
        self.repos = MagicMock()
        self.invest = MagicMock()
        self.ledger = LedgerMutationService(repos=self.repos, invest_service=self.invest)

    def _criar_despesa(
        self,
        *,
        descricao: str = "Café",
        valor: str = "15.00",
        parcela_atual: int | None = None,
        total_parcelas: int | None = None,
    ) -> LancamentoTransacao:
        return LancamentoTransacao(
            descricao=descricao,
            valor=Decimal(valor),
            data_compra=date(2026, 12, 10),
            mes_competencia="2026-Dezembro",
            tipo=TipoTransacao.SAIDA,
            categoria="Lanche",
            conta_ou_cartao="Santander Credito",
            parcela_atual=parcela_atual,
            total_parcelas=total_parcelas,
        )

    def test_resolver_categoria_no_catalogo(self) -> None:
        self.repos.catalogo.id_categoria.return_value = "cat-1"
        self.repos.catalogo.nome_categoria_por_id.return_value = "Casa & Cozinha"
        self.assertEqual(self.ledger.resolver_categoria_no_catalogo("casa"), "Casa & Cozinha")

        self.repos.catalogo.id_categoria.side_effect = KeyError("inexistente")
        self.assertIsNone(self.ledger.resolver_categoria_no_catalogo("inexistente"))

    def test_resolver_pessoa(self) -> None:
        self.repos.pessoas.resolver_nome_pessoa.return_value = "Aloisio"
        self.assertEqual(self.ledger.resolver_pessoa("aloisio"), "Aloisio")

        self.repos.pessoas = None
        self.assertIsNone(self.ledger.resolver_pessoa("aloisio"))

    def test_registrar_despesa_unica(self) -> None:
        self.repos.transacoes.criar_lancamento.return_value = "tx-1"
        despesa = self._criar_despesa()

        res = self.ledger.registrar_despesa(despesa)

        self.assertIsInstance(res, ResultadoDespesa)
        self.assertEqual(res.page_id, "tx-1")
        self.assertEqual(res.parcelas_futuras, ())
        self.assertFalse(res.vinculado_parcelas)
        self.repos.meses.garantir_mes.assert_called_once_with(2026, 12)
        self.repos.parcelas.garantir_parcela.assert_not_called()
        self.repos.transacoes.criar_lancamento.assert_called_once_with(despesa)

    def test_registrar_despesa_parcelada_vincula_mestre_e_projeta_futuras(self) -> None:
        self.repos.parcelas.garantir_parcela.return_value = "parc-mestre-1"
        self.repos.transacoes.criar_lancamento.side_effect = ["tx-1", "tx-2", "tx-3"]
        despesa = self._criar_despesa(
            descricao="Tênis",
            valor="100.00",
            parcela_atual=1,
            total_parcelas=3,
        )

        res = self.ledger.registrar_despesa(despesa)

        self.assertEqual(res.page_id, "tx-1")
        self.assertTrue(res.vinculado_parcelas)
        self.assertEqual(res.lancamento.compra_parcelada_id, "parc-mestre-1")
        self.assertEqual(len(res.parcelas_futuras), 2)
        for futura in res.parcelas_futuras:
            self.assertEqual(futura.compra_parcelada_id, "parc-mestre-1")

        self.assertEqual(
            self.repos.meses.garantir_mes.call_args_list,
            [call(2026, 12), call(2027, 1), call(2027, 2)],
        )
        self.repos.parcelas.garantir_parcela.assert_called_once_with(despesa)
        self.assertEqual(self.repos.transacoes.criar_lancamento.call_count, 3)

    def test_registrar_despesa_dry_run_nao_escreve_nos_repos(self) -> None:
        despesa = self._criar_despesa(
            descricao="Tênis",
            valor="100.00",
            parcela_atual=1,
            total_parcelas=3,
        )

        res = self.ledger.registrar_despesa(despesa, dry_run=True)

        self.assertEqual(res.page_id, "dry-run-id")
        self.assertEqual(len(res.parcelas_futuras), 2)
        self.assertFalse(res.vinculado_parcelas)
        self.repos.meses.garantir_mes.assert_not_called()
        self.repos.parcelas.garantir_parcela.assert_not_called()
        self.repos.transacoes.criar_lancamento.assert_not_called()

    def test_registrar_reembolso(self) -> None:
        lanc = LancamentoTransacao(
            descricao="Pix Reembolso Aloisio",
            valor=Decimal("137.50"),
            data_compra=date(2026, 12, 4),
            mes_competencia="2026-Dezembro",
            tipo=TipoTransacao.REEMBOLSO,
            categoria="Emprestimo cartão",
            conta_ou_cartao="Santander Conta",
            pessoa="Aloisio",
        )
        self.repos.transacoes.criar_lancamento.return_value = "reemb-1"

        res_dry = self.ledger.registrar_reembolso(lanc, dry_run=True)
        self.assertEqual(res_dry.page_id, "dry-run-id")
        self.repos.meses.garantir_mes.assert_not_called()
        self.repos.transacoes.criar_lancamento.assert_not_called()

        res = self.ledger.registrar_reembolso(lanc)
        self.assertEqual(res.page_id, "reemb-1")
        self.repos.meses.garantir_mes.assert_called_once_with(2026, 12)
        self.repos.transacoes.criar_lancamento.assert_called_once_with(lanc)

    def test_registrar_aporte_e_exige_invest_service(self) -> None:
        lanc = LancamentoTransacao(
            descricao="Aporte IPCA+",
            valor=Decimal("509.14"),
            data_compra=date(2026, 11, 30),
            mes_competencia="2026-Novembro",
            tipo=TipoTransacao.MOVIMENTACAO_INTERNA,
            categoria="Investimento",
            conta_ou_cartao="Santander Conta",
        )
        self.repos.transacoes.criar_lancamento.return_value = "tx-aporte-1"

        res_dry = self.ledger.registrar_aporte(
            lanc,
            ativo_id="ativo-1",
            ativo_nome="IPCA+",
            quantidade=Decimal("0.15"),
            dry_run=True,
        )
        self.assertEqual(res_dry.transacao_page_id, "dry-run-tx-id")
        self.repos.meses.garantir_mes.assert_not_called()
        self.repos.transacoes.criar_lancamento.assert_not_called()
        self.invest.registrar_aporte.assert_not_called()

        res = self.ledger.registrar_aporte(
            lanc,
            ativo_id="ativo-1",
            ativo_nome="IPCA+",
            quantidade=Decimal("0.15"),
        )
        self.assertIsInstance(res, ResultadoAporte)
        self.assertEqual(res.transacao_page_id, "tx-aporte-1")
        self.repos.meses.garantir_mes.assert_called_once_with(2026, 11)
        self.repos.transacoes.criar_lancamento.assert_called_once_with(lanc)
        self.invest.registrar_aporte.assert_called_once_with(
            ativo_id="ativo-1",
            ativo_nome="IPCA+",
            valor_total=Decimal("509.14"),
            data_aporte=date(2026, 11, 30),
            quantidade=Decimal("0.15"),
            dry_run=False,
        )

        ledger_sem_inv = LedgerMutationService(repos=self.repos, invest_service=None)
        with self.assertRaises(RuntimeError):
            ledger_sem_inv.registrar_aporte(lanc, ativo_id="ativo-1", ativo_nome="IPCA+")

    def test_registrar_salario(self) -> None:
        self.repos.transacoes.criar_lancamento.return_value = "sal-1"
        res = self.ledger.registrar_salario(
            valor=Decimal("3716.73"),
            mes_competencia="2027-Janeiro",
            data_referencia=date(2026, 12, 18),
        )
        self.assertIsInstance(res, ResultadoLancamentoSimples)
        self.assertEqual(res.page_id, "sal-1")
        self.assertEqual(res.lancamento.tipo, TipoTransacao.ENTRADA)
        self.assertEqual(res.lancamento.recorrencia, Recorrencia.FIXO)
        self.assertEqual(res.lancamento.status, StatusTransacao.REALIZADO)
        self.assertTrue(res.lancamento.eh_entrada_na_conta)
        self.assertEqual(res.lancamento.conta_ou_cartao, "Santander Conta")
        self.repos.meses.garantir_mes.assert_called_once_with(2027, 1)
        self.repos.transacoes.criar_lancamento.assert_called_once_with(res.lancamento)

    def test_registrar_pagamento_fatura(self) -> None:
        self.repos.transacoes.criar_lancamento.return_value = "pf-1"
        res = self.ledger.registrar_pagamento_fatura(
            cartao="Santander Credito",
            valor=Decimal("2479.48"),
            mes_competencia="2027-Janeiro",
            conta_origem="Santander Conta",
            data_referencia=date(2026, 12, 19),
        )
        self.assertEqual(res.page_id, "pf-1")
        self.assertEqual(res.lancamento.tipo, TipoTransacao.PAGAR_FATURA)
        self.assertEqual(res.lancamento.conta_ou_cartao, "Santander Conta")
        self.assertEqual(res.lancamento.conta_destino, "Santander Credito")
        self.repos.meses.garantir_mes.assert_called_once_with(2027, 1)
        self.repos.transacoes.criar_lancamento.assert_called_once_with(res.lancamento)

    def test_confirmar_e_excluir_lancamentos(self) -> None:
        self.ledger.confirmar_previsto_por_id("p-1", dry_run=True)
        self.repos.transacoes.marcar_como_realizado.assert_not_called()
        self.ledger.confirmar_previsto_por_id("p-1")
        self.repos.transacoes.marcar_como_realizado.assert_called_once_with("p-1")

        self.repos.transacoes.buscar_previsto_por_nome.return_value = None
        self.assertIsNone(self.ledger.confirmar_previsto_por_termo("Inexistente"))

        self.repos.transacoes.buscar_previsto_por_nome.return_value = {
            "page_id": "p-2",
            "descricao": "Condomínio SP",
            "valor": Decimal("250.00"),
        }
        conf = self.ledger.confirmar_previsto_por_termo("Condomínio")
        self.assertEqual(conf, ResultadoConfirmacao("p-2", "Condomínio SP", Decimal("250.00")))
        self.repos.transacoes.marcar_como_realizado.assert_called_with("p-2")

        self.ledger.excluir_lancamento("p-2", dry_run=True)
        self.repos.transacoes.excluir_lancamento.assert_not_called()
        self.ledger.excluir_lancamento("p-2")
        self.repos.transacoes.excluir_lancamento.assert_called_once_with("p-2")


class TestTelegramComLedgerInjetado(unittest.TestCase):
    """Prova que `TelegramBotService` cruza apenas o seam `ledger` para mutações."""

    def setUp(self) -> None:
        self.config = MagicMock()
        self.config.telegram_bot_token = "fake_token"
        self.config.telegram_chat_id = "123456"
        self.config.cartoes = {}
        self.telegram = MagicMock()
        self.ledger = MagicMock()
        self.bot = TelegramBotService(
            config=self.config,
            client=MagicMock(),
            telegram_client=self.telegram,
            repos=MagicMock(),
            ledger=self.ledger,
        )

    def test_callback_confirmar_e_excluir_delegam_ao_ledger(self) -> None:
        self.bot._tratar_callback("cb-1", "confirmar:tx-1", chat_id="123456")
        self.ledger.confirmar_previsto_por_id.assert_called_once_with("tx-1", dry_run=False)

        self.bot._tratar_callback("cb-2", "excluir:tx-2", chat_id="123456")
        self.ledger.excluir_lancamento.assert_called_once_with("tx-2", dry_run=False)

    def test_gasto_texto_delega_ao_ledger(self) -> None:
        lanc = LancamentoTransacao(
            descricao="",
            nome_fantasia="cafe",
            valor=Decimal("12.00"),
            data_compra=date(2026, 12, 20),
            mes_competencia="2026-Dezembro",
            tipo=TipoTransacao.SAIDA,
            categoria="Lanche",
            conta_ou_cartao="Santander Credito",
            uso_dinheiro="Nao essencial",
        )
        self.ledger.registrar_despesa.return_value = ResultadoDespesa(
            page_id="tx-novo",
            lancamento=lanc,
            parcelas_futuras=(),
            vinculado_parcelas=False,
        )

        self.bot._tratar_gasto_texto("cafe ; 12 ; lanche", chat_id="123456")

        self.ledger.registrar_despesa.assert_called_once()
        enviada = self.telegram.enviar_mensagem.call_args[0][0]
        self.assertIn("cafe", enviada)
        markup = self.telegram.enviar_mensagem.call_args[1]["reply_markup"]
        self.assertEqual(markup["inline_keyboard"][0][0]["callback_data"], "excluir:tx-novo")


if __name__ == "__main__":
    unittest.main()
