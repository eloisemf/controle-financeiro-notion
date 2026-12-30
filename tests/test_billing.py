"""Testes unitários para `CalculadoraFatura` e projeção de parcelas."""

from __future__ import annotations

import unittest
from datetime import date
from decimal import Decimal

from financas.domain.billing import (
    CalculadoraFatura,
    adicionar_meses,
    formatar_mes_competencia,
)
from financas.domain.models import (
    DEFAULT_CARTOES,
    GastoFixo,
    LancamentoTransacao,
    TipoTransacao,
)


class TestCalculadoraFatura(unittest.TestCase):
    def setUp(self) -> None:
        self.calc = CalculadoraFatura()
        self.inter = DEFAULT_CARTOES["Inter Credito"]
        self.santander = DEFAULT_CARTOES["Santander Credito"]
        self.bradesco = DEFAULT_CARTOES["Bradesco Credito"]

    def test_fechamento_inter_dias_corridos(self) -> None:
        self.assertEqual(
            self.calc.data_fechamento(self.inter, 2026, 11),
            date(2026, 10, 31),
        )

    def test_fechamento_santander_pula_feriado_consciencia_negra(self) -> None:
        self.assertEqual(
            self.calc.data_fechamento(self.santander, 2026, 11),
            date(2026, 11, 19),
        )

    def test_fechamento_bradesco_dias_uteis(self) -> None:
        self.assertEqual(
            self.calc.data_fechamento(self.bradesco, 2026, 12),
            date(2026, 11, 16),
        )

    def test_compra_antes_do_fechamento_entra_na_fatura_atual_mes_fechamento(self) -> None:
        self.assertEqual(
            self.calc.competencia_fatura(self.inter, date(2026, 10, 30)),
            (2026, 10),
        )

    def test_compra_no_dia_do_fechamento_entra_na_proxima_fatura(self) -> None:
        self.assertEqual(
            self.calc.competencia_fatura(self.inter, date(2026, 10, 31)),
            (2026, 11),
        )

    def test_competencia_bradesco_mes_fechamento(self) -> None:
        self.assertEqual(
            self.calc.competencia_fatura(self.bradesco, date(2026, 11, 15)),
            (2026, 11),
        )
        self.assertEqual(
            self.calc.competencia_fatura(self.bradesco, date(2026, 11, 16)),
            (2026, 12),
        )

    def test_competencia_por_vencimento(self) -> None:
        self.assertEqual(
            self.calc.competencia_por_vencimento(self.inter, 2026, 10),
            (2026, 9),
        )
        self.assertEqual(
            self.calc.competencia_por_vencimento(self.bradesco, 2026, 11),
            (2026, 10),
        )
        self.assertEqual(
            self.calc.competencia_por_vencimento(self.santander, 2026, 11),
            (2026, 11),
        )

    def test_competencia_santander(self) -> None:
        self.assertEqual(
            self.calc.competencia_fatura(self.santander, date(2026, 11, 18)),
            (2026, 11),
        )
        self.assertEqual(
            self.calc.competencia_fatura(self.santander, date(2026, 11, 19)),
            (2026, 12),
        )

    def test_projecao_parcelas_futuras(self) -> None:
        compra = LancamentoTransacao(
            descricao="Curso Python - Parc 02/04",
            valor=Decimal("150.00"),
            data_compra=date(2026, 9, 15),
            mes_competencia="2026-Novembro",
            tipo=TipoTransacao.SAIDA,
            categoria="Cursos",
            conta_ou_cartao="Inter Credito",
            parcela_atual=2,
            total_parcelas=4,
        )
        futuras = self.calc.projetar_parcelas_futuras(compra)
        self.assertEqual(len(futuras), 2)
        self.assertEqual(futuras[0].mes_competencia, "2026-Dezembro")
        self.assertEqual(futuras[0].parcela_atual, 3)
        self.assertEqual(futuras[0].descricao_com_parcela, "Curso Python - Parc 03/04")
        self.assertEqual(futuras[1].mes_competencia, "2027-Janeiro")
        self.assertEqual(futuras[1].parcela_atual, 4)
        self.assertEqual(futuras[1].descricao_com_parcela, "Curso Python - Parc 04/04")

    def test_utilitarios_mes(self) -> None:
        self.assertEqual(adicionar_meses(2026, 11, 3), (2027, 2))
        self.assertEqual(formatar_mes_competencia(2026, 3), "2026-Março")

    def test_data_cobranca_para_competencia_cartao_e_conta(self) -> None:
        spotify = GastoFixo(
            nome="Spotify",
            valor_meu=Decimal("10.89"),
            valor_cobrado=Decimal("10.89"),
            categoria="Streamings",
            pago_com="Santander Credito",
            dia_cobranca=17,
        )
        meli = GastoFixo(
            nome="Meli+",
            valor_meu=Decimal("14.90"),
            valor_cobrado=Decimal("19.90"),
            categoria="Streamings",
            pago_com="Santander Credito",
            dia_cobranca=29,
        )
        aluguel = GastoFixo(
            nome="Aluguel",
            valor_meu=Decimal("519.85"),
            valor_cobrado=Decimal("519.85"),
            categoria="Casa",
            pago_com="Santander Conta",
            dia_cobranca=1,
        )
        self.assertEqual(
            self.calc.data_cobranca_para_competencia(spotify, 2026, 11, self.santander),
            date(2026, 11, 17),
        )
        self.assertEqual(
            self.calc.data_cobranca_para_competencia(meli, 2026, 11, self.santander),
            date(2026, 10, 29),
        )
        self.assertEqual(
            self.calc.data_cobranca_para_competencia(aluguel, 2026, 11, None),
            date(2026, 11, 1),
        )
        hbo = GastoFixo(
            nome="HBO Max",
            valor_meu=Decimal("22.45"),
            valor_cobrado=Decimal("22.45"),
            categoria="Streamings",
            pago_com="Bradesco Credito",
            dia_cobranca=28,
        )
        self.assertEqual(
            self.calc.data_cobranca_para_competencia(hbo, 2026, 11, self.bradesco),
            date(2026, 10, 28),
        )
        celular = GastoFixo(
            nome="Celular",
            valor_meu=Decimal("30.00"),
            valor_cobrado=Decimal("30.00"),
            categoria="Utilidade",
            pago_com="Bradesco Credito",
            dia_cobranca=15,
        )
        self.assertEqual(
            self.calc.data_cobranca_para_competencia(celular, 2026, 11, self.bradesco),
            date(2026, 11, 15),
        )

    def test_data_cobranca_conta_corrente_respeita_virada_dia_25(self) -> None:
        aluguel = GastoFixo(
            nome="Aluguel",
            valor_meu=Decimal("519.85"),
            valor_cobrado=Decimal("519.85"),
            categoria="Aluguel",
            pago_com="Santander Conta",
            dia_cobranca=1,
        )
        ajuda_mae = GastoFixo(
            nome="Ajuda Mãe",
            valor_meu=Decimal("200.00"),
            valor_cobrado=Decimal("200.00"),
            categoria="Ajuda Familiar",
            pago_com="Santander Conta",
            dia_cobranca=7,
        )
        dia_24 = GastoFixo(
            nome="Conta dia 24",
            valor_meu=Decimal("100.00"),
            valor_cobrado=Decimal("100.00"),
            categoria="Diversos",
            pago_com="Santander Conta",
            dia_cobranca=24,
        )
        dia_25 = GastoFixo(
            nome="Conta dia 25",
            valor_meu=Decimal("100.00"),
            valor_cobrado=Decimal("100.00"),
            categoria="Diversos",
            pago_com="Santander Conta",
            dia_cobranca=25,
        )
        condominio = GastoFixo(
            nome="Condomínio SP",
            valor_meu=Decimal("250.00"),
            valor_cobrado=Decimal("250.00"),
            categoria="Condominio",
            pago_com="Santander Conta",
            dia_cobranca=26,
        )
        luz = GastoFixo(
            nome="Luz",
            valor_meu=Decimal("150.00"),
            valor_cobrado=Decimal("150.00"),
            categoria="Luz",
            pago_com="Santander Conta",
            dia_cobranca=27,
        )
        dia_31 = GastoFixo(
            nome="Conta dia 31",
            valor_meu=Decimal("100.00"),
            valor_cobrado=Decimal("100.00"),
            categoria="Diversos",
            pago_com="Santander Conta",
            dia_cobranca=31,
        )

        self.assertEqual(
            self.calc.data_cobranca_para_competencia(aluguel, 2027, 1, None),
            date(2027, 1, 1),
        )
        self.assertEqual(
            self.calc.data_cobranca_para_competencia(ajuda_mae, 2027, 1, None),
            date(2027, 1, 7),
        )
        self.assertEqual(
            self.calc.data_cobranca_para_competencia(dia_24, 2027, 1, None),
            date(2027, 1, 24),
        )
        self.assertEqual(
            self.calc.data_cobranca_para_competencia(dia_25, 2027, 1, None),
            date(2026, 12, 25),
        )
        self.assertEqual(
            self.calc.data_cobranca_para_competencia(condominio, 2026, 12, None),
            date(2026, 11, 26),
        )
        self.assertEqual(
            self.calc.data_cobranca_para_competencia(condominio, 2027, 1, None),
            date(2026, 12, 26),
        )
        self.assertEqual(
            self.calc.data_cobranca_para_competencia(condominio, 2027, 2, None),
            date(2027, 1, 26),
        )
        self.assertEqual(
            self.calc.data_cobranca_para_competencia(luz, 2027, 1, None),
            date(2026, 12, 27),
        )
        self.assertEqual(
            self.calc.data_cobranca_para_competencia(luz, 2027, 2, None),
            date(2027, 1, 27),
        )
        self.assertEqual(
            self.calc.data_cobranca_para_competencia(dia_31, 2027, 3, None),
            date(2027, 2, 28),
        )

    def test_calcular_inicio_fim_parcelas(self) -> None:
        from financas.domain.billing import calcular_inicio_fim_parcelas

        ini, fim = calcular_inicio_fim_parcelas("2026-Novembro", 1, 5)
        self.assertEqual((ini, fim), ("novembro/26", "março/27"))

        ini2, fim2 = calcular_inicio_fim_parcelas("2026-Novembro", 4, 4)
        self.assertEqual((ini2, fim2), ("agosto/26", "novembro/26"))

    def test_competencia_e_dias_restantes_ciclo_dia_26(self) -> None:
        from financas.domain.billing import competencia_ciclo_atual, dias_restantes_ciclo

        self.assertEqual(competencia_ciclo_atual(date(2026, 11, 15)), (2026, 11))
        self.assertEqual(dias_restantes_ciclo(date(2026, 11, 15)), 11)

        self.assertEqual(competencia_ciclo_atual(date(2026, 11, 25)), (2026, 11))
        self.assertEqual(dias_restantes_ciclo(date(2026, 11, 25)), 1)

        self.assertEqual(competencia_ciclo_atual(date(2026, 11, 26)), (2026, 12))
        self.assertEqual(dias_restantes_ciclo(date(2026, 11, 26)), 30)

        self.assertEqual(competencia_ciclo_atual(date(2026, 12, 26)), (2027, 1))

    def test_competencia_conta_corrente_virada_dia_25(self) -> None:
        from financas.domain.billing import competencia_conta_corrente

        self.assertEqual(competencia_conta_corrente(date(2026, 11, 24)), (2026, 11))
        self.assertEqual(competencia_conta_corrente(date(2026, 11, 25)), (2026, 12))
        self.assertEqual(competencia_conta_corrente(date(2026, 11, 30)), (2026, 12))
        self.assertEqual(competencia_conta_corrente(date(2026, 12, 24)), (2026, 12))
        self.assertEqual(competencia_conta_corrente(date(2026, 12, 25)), (2027, 1))


if __name__ == "__main__":
    unittest.main()
