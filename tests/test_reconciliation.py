"""Testes puros do `ReconciliationPlanner` (zero mocks, zero I/O)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
import unittest

from financas.domain.models import (
    ChaveIdempotencia,
    ChaveParcialTransacao,
    GastoFixo,
    LancamentoTransacao,
    Periodicidade,
    StatusTransacao,
    TipoTransacao,
    VinculoGastoFixo,
)
from financas.domain.reconciliation import (
    AcaoConciliarPrevisto,
    AcaoCriarLancamento,
    AcaoIgnorar,
    AcaoPreencherNomeFatura,
    AcaoVincularMes,
    ReconciliationPlanner,
    ReconciliationSnapshot,
)


class TestReconciliationPlanner(unittest.TestCase):
    """Exercita diretamente a interface pública pura `planejar(...)`."""

    def test_conciliacao_fixo_com_alerta_variacao_e_imutabilidade_snapshot(self) -> None:
        fixo_luz = GastoFixo(
            nome="Luz",
            nome_na_fatura="enel",
            valor_meu=Decimal("100.00"),
            valor_cobrado=Decimal("100.00"),
            categoria="Luz",
            periodicidade=Periodicidade.MENSAL,
            ativo=True,
            pago_com="Santander Conta",
            page_id="gf-luz",
        )
        snapshot = ReconciliationSnapshot(
            gastos_fixos_ativos=(fixo_luz,),
            vinculos_fixos_por_mes={
                "2026-Dezembro": {
                    "gf-luz": VinculoGastoFixo("tx-luz", StatusTransacao.PREVISTO.value, "2026-12-27")
                }
            },
        )
        item = LancamentoTransacao(
            descricao="ENEL SP",
            valor=Decimal("131.00"),
            data_compra=date(2026, 12, 27),
            mes_competencia="2026-Dezembro",
            tipo=TipoTransacao.SAIDA,
            categoria="Luz",
            conta_ou_cartao="Santander Conta",
        )

        plano = ReconciliationPlanner().planejar([item], snapshot)

        self.assertEqual(len(plano.acoes), 1)
        self.assertIsInstance(plano.acoes[0], AcaoConciliarPrevisto)
        self.assertEqual(len(plano.alertas_variacao_fixos), 1)
        self.assertIn("+31.0%", plano.alertas_variacao_fixos[0])
        # Snapshot original não foi mutado
        self.assertEqual(
            snapshot.vinculos_fixos_por_mes["2026-Dezembro"]["gf-luz"].status,
            StatusTransacao.PREVISTO.value,
        )

    def test_match_manual_telegram_e_virada_mes_parcelado(self) -> None:
        chave_manual_simples = ChaveIdempotencia("", 2000, "2026-Dezembro", "santander credito", "2026-12-09")
        chave_manual_parc = ChaveIdempotencia(
            "salto - parc 02/02", 9950, "2026-Dezembro", "santander credito", "2026-12-01"
        )
        snapshot = ReconciliationSnapshot(
            chaves_por_mes={
                "2026-Dezembro": {
                    chave_manual_simples: "tx-manual-1",
                    chave_manual_parc: "tx-manual-2",
                }
            }
        )
        itens = [
            LancamentoTransacao(
                descricao="PADARIA DO ZE",
                valor=Decimal("20.00"),
                data_compra=date(2026, 12, 10),
                mes_competencia="2026-Dezembro",
                tipo=TipoTransacao.SAIDA,
                categoria="Lanche",
                conta_ou_cartao="Santander Credito",
            ),
            LancamentoTransacao(
                descricao="LOJA SAPATOS",
                valor=Decimal("99.50"),
                data_compra=date(2026, 12, 30),
                mes_competencia="2026-Dezembro",
                tipo=TipoTransacao.SAIDA,
                categoria="Sapato",
                conta_ou_cartao="Santander Credito",
                parcela_atual=2,
                total_parcelas=2,
            ),
        ]

        plano = ReconciliationPlanner().planejar(itens, snapshot)

        self.assertEqual(len(plano.acoes), 2)
        self.assertIsInstance(plano.acoes[0], AcaoPreencherNomeFatura)
        self.assertEqual(plano.acoes[0].transacao_page_id, "tx-manual-1")
        self.assertIsInstance(plano.acoes[1], AcaoPreencherNomeFatura)
        self.assertEqual(plano.acoes[1].transacao_page_id, "tx-manual-2")

    def test_ocr_equivalente_orfa_e_projecao_parcelas(self) -> None:
        chave_ocr = ChaveIdempotencia(
            "mercdo livre - parc 01/03", 10000, "2026-Dezembro", "santander credito", "2026-12-10"
        )
        chave_orfa = ChaveParcialTransacao("cafe especial", 3500, "santander credito")
        snapshot = ReconciliationSnapshot(
            chaves_por_mes={"2026-Dezembro": {chave_ocr: "tx-ocr-1"}},
            orfas={chave_orfa: "tx-orfa-1"},
        )
        itens = [
            LancamentoTransacao(
                descricao="MERCADO LIVRE",
                valor=Decimal("100.03"),
                data_compra=date(2026, 12, 11),
                mes_competencia="2026-Dezembro",
                tipo=TipoTransacao.SAIDA,
                categoria="Diversos",
                conta_ou_cartao="Santander Credito",
                parcela_atual=1,
                total_parcelas=3,
            ),
            LancamentoTransacao(
                descricao="CAFE ESPECIAL",
                valor=Decimal("35.00"),
                data_compra=date(2026, 12, 12),
                mes_competencia="2026-Dezembro",
                tipo=TipoTransacao.SAIDA,
                categoria="Lanche",
                conta_ou_cartao="Santander Credito",
            ),
        ]

        plano = ReconciliationPlanner().planejar(itens, snapshot)

        self.assertEqual(plano.parcelas_futuras_projetadas, 2)
        self.assertEqual(plano.meses_necessarios, ((2026, 12), (2027, 1), (2027, 2)))
        self.assertIsInstance(plano.acoes[0], AcaoIgnorar)  # OCR 01/03 reconhecida
        self.assertIsInstance(plano.acoes[1], AcaoCriarLancamento)  # 02/03 projetada
        self.assertIsInstance(plano.acoes[2], AcaoCriarLancamento)  # 03/03 projetada
        self.assertIsInstance(plano.acoes[3], AcaoVincularMes)  # órfã religada

        gravados, conciliados, religados, ignorados = plano.resumir_buckets()
        self.assertEqual(len(gravados), 2)
        self.assertEqual(len(conciliados), 0)
        self.assertEqual(len(religados), 1)
        self.assertEqual(len(ignorados), 1)


if __name__ == "__main__":
    unittest.main()
