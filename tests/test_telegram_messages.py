"""Testes unitários para os formatadores puros em `financas.telegram.messages`."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
import unittest

from financas.domain.models import LancamentoTransacao, TipoTransacao
from financas.services.ledger import ResultadoDespesa
from financas.telegram import messages as msg_fmt


class TestTelegramMessages(unittest.TestCase):
    """Cobre formatação Markdown, escaping e teclados inline/reply sem depender de I/O."""

    def test_teclado_excluir_e_confirmar_previstos(self) -> None:
        self.assertEqual(
            msg_fmt.teclado_excluir("tx-1"),
            {
                "inline_keyboard": [
                    [{"text": "🗑️ Desfazer / Excluir Lançamento", "callback_data": "excluir:tx-1"}]
                ]
            },
        )
        teclado_um = msg_fmt.teclado_confirmar_previstos([{"descricao": "Aluguel"}])
        self.assertTrue(teclado_um["one_time_keyboard"])
        self.assertEqual(teclado_um["keyboard"], [[{"text": "/confirmar Aluguel"}]])

        teclado_dois = msg_fmt.teclado_confirmar_previstos(
            [{"descricao": "Aluguel"}, {"descricao": "Internet"}]
        )
        self.assertFalse(teclado_dois["one_time_keyboard"])
        self.assertEqual(len(teclado_dois["keyboard"]), 2)

    def test_mensagem_despesa_registrada_simples_e_parcelada_com_escape(self) -> None:
        simples = LancamentoTransacao(
            descricao="LOJA*TESTE",
            nome_fantasia="Cafe_Especial",
            valor=Decimal("19.90"),
            data_compra=date(2026, 12, 20),
            mes_competencia="2026-Dezembro",
            tipo=TipoTransacao.SAIDA,
            categoria="Lanche",
            conta_ou_cartao="Santander Credito",
            uso_dinheiro="Nao essencial",
        )
        txt_simples = msg_fmt.mensagem_despesa_registrada(
            ResultadoDespesa(
                page_id="tx-1",
                lancamento=simples,
                parcelas_futuras=(),
                vinculado_parcelas=False,
            )
        )
        self.assertIn(r"Cafe\_Especial", txt_simples)
        self.assertIn("R$ 19,90", txt_simples)
        self.assertNotIn("Parcelamento:", txt_simples)

        parc1 = LancamentoTransacao(
            descricao="Tênis",
            valor=Decimal("100.00"),
            data_compra=date(2026, 12, 20),
            mes_competencia="2026-Dezembro",
            tipo=TipoTransacao.SAIDA,
            categoria="Sapato",
            conta_ou_cartao="Santander Credito",
            uso_dinheiro="Nao essencial",
            parcela_atual=1,
            total_parcelas=3,
        )
        parc2 = LancamentoTransacao(
            descricao="Tênis",
            valor=Decimal("100.00"),
            data_compra=date(2027, 1, 20),
            mes_competencia="2027-Janeiro",
            tipo=TipoTransacao.SAIDA,
            categoria="Sapato",
            conta_ou_cartao="Santander Credito",
            uso_dinheiro="Nao essencial",
            parcela_atual=2,
            total_parcelas=3,
        )
        txt_parc = msg_fmt.mensagem_despesa_registrada(
            ResultadoDespesa(
                page_id="tx-2",
                lancamento=parc1,
                parcelas_futuras=(parc2,),
                vinculado_parcelas=True,
            ),
            bloco_comprometimento="📊 Projeção ok",
        )
        self.assertIn("01/03 (+1 futura(s) projetada(s)) • vinculado em 📦 Parcelas", txt_parc)
        self.assertIn("📊 Projeção ok", txt_parc)

    def test_mensagem_lembrete_salario(self) -> None:
        msg_sem, tec_sem = msg_fmt.mensagem_lembrete_salario("2027-Janeiro", None)
        self.assertIsNone(tec_sem)
        self.assertIn("2027-Janeiro", msg_sem)
        self.assertIn("/salario [valor]", msg_sem)

        msg_com, tec_com = msg_fmt.mensagem_lembrete_salario(
            "2027-Janeiro", Decimal("3716.73")
        )
        self.assertIsNotNone(tec_com)
        assert tec_com is not None
        self.assertIn("R$ 3.716,73", msg_com)
        self.assertEqual(tec_com["keyboard"], [[{"text": "/salario 3716,73"}]])

    def test_mensagem_lembrete_cartoes(self) -> None:
        msg_vazio, tec_vazio = msg_fmt.mensagem_lembrete_cartoes("2026-Dezembro", [])
        self.assertIsNone(tec_vazio)
        self.assertIn("Fechamento do Dia 25 (2026-Dezembro)", msg_vazio)

        msg_ativo, tec_ativo = msg_fmt.mensagem_lembrete_cartoes(
            "2026-Dezembro",
            [("Santander Credito", Decimal("2479.07")), ("Bradesco Credito", Decimal("321.39"))],
        )
        self.assertIsNotNone(tec_ativo)
        assert tec_ativo is not None
        self.assertIn("R$ 2.479,07", msg_ativo)
        self.assertIn("R$ 321,39", msg_ativo)
        self.assertIn("Parcela Atual", msg_ativo)
        self.assertFalse(tec_ativo["one_time_keyboard"])
        self.assertEqual(
            tec_ativo["keyboard"][0][0]["text"],
            "/pagar_fatura Santander Credito ; 2479,07 ; 2026-Dezembro",
        )

    def test_mensagem_pagamento_fatura_lembra_parcelas(self) -> None:
        msg = msg_fmt.mensagem_pagamento_fatura_registrado(
            "Santander Credito", Decimal("2479.48"), "Santander Conta", "2027-Janeiro"
        )
        self.assertIn("Parcela Atual", msg)
        self.assertIn("📦 Parcelas", msg)


if __name__ == "__main__":
    unittest.main()
