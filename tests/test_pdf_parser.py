"""Testes unitários para os extratores de documentos (`financas.parsers`) e `MascaradorDadosSensiveis`."""

from __future__ import annotations

import unittest
from datetime import date
from decimal import Decimal

from financas.domain.models import Pessoa, TipoTransacao
from financas.parsers import (
    BradescoCartoesPdfParser,
    BradescoContaPdfParser,
    InterFaturaPdfParser,
    MascaradorDadosSensiveis,
    SantanderCartaoVisionParser,
    SantanderCartoesPdfParser,
    SantanderExtratoCsvParser,
)


class TestDocumentParsers(unittest.TestCase):
    def test_mascarador_oculta_cartao_e_cpf(self) -> None:
        bruto = "Cliente 123.456.789-00 Cartão 5432 **** **** 9876"
        mascarado = MascaradorDadosSensiveis.mascarar(bruto)
        self.assertNotIn("123.456.789-00", mascarado)
        self.assertNotIn("5432", mascarado)
        self.assertNotIn("9876", mascarado)

    def test_parse_texto_inter_ignora_pagamento_e_extrai_parcela(self) -> None:
        amostra = (
            "Fatura atual R$ 132,90\n"
            "**** **** **** **** 07/10/2026 R$ 132, 90\n"
            "12 de jan. 2026 LOJA ONLINE (Parcela 09 de 10) - R$ 132,90\n"
            "08 de set. 2026 PAGTO DEBITO AUTOMATICO - + R$ 167,80\n"
        )
        parser = InterFaturaPdfParser(nome_cartao="Inter Credito")
        itens = parser.parse_texto(amostra)

        self.assertEqual(len(itens), 1)
        item = itens[0]
        self.assertEqual(item.descricao, "LOJA ONLINE")
        self.assertEqual(item.descricao_com_parcela, "LOJA ONLINE - Parc 09/10")
        self.assertEqual(item.valor, Decimal("132.90"))
        self.assertEqual(item.data_compra, date(2026, 1, 12))
        self.assertEqual(item.mes_competencia, "2026-Setembro")
        self.assertEqual(item.parcela_atual, 9)
        self.assertEqual(item.total_parcelas, 10)

    def test_parse_bradesco_cartoes_extrai_fixos_e_parcelas(self) -> None:
        amostra = (
            "Fatura Mensal\n"
            "26/09 PAGTO ANTECIPADO PIX 851,79 -\n"
            "16/09 correio*Correios Cel SAO PAULO 30,00\n"
            "28/09 DM     *HELP.HBOMAX.CO NEW YORK 22,45\n"
            "23/11 LOJA*ELETRONICOS11/12 SAO PAULO 95,66\n"
            "Total da fatura em real 565,77\n"
            "Total Utilizado Disponível em\n"
            "19/10/2026\n"
        )
        parser = BradescoCartoesPdfParser()
        itens = parser.parse_texto(amostra)
        self.assertEqual(len(itens), 3)
        self.assertEqual(itens[0].descricao, "correio*Correios Cel")
        self.assertEqual(itens[0].data_compra, date(2026, 9, 16))
        self.assertEqual(itens[0].mes_competencia, "2026-Outubro")
        self.assertEqual(itens[1].descricao, "DM *HELP.HBOMAX.CO")
        self.assertEqual(itens[2].descricao, "LOJA*ELETRONICOS")
        self.assertEqual(itens[2].parcela_atual, 11)
        self.assertEqual(itens[2].total_parcelas, 12)
        self.assertEqual(itens[2].data_compra, date(2025, 11, 23))

    def test_parse_bradesco_conta_reembolso_e_movimentacao_interna(self) -> None:
        amostra = (
            "14/10/2026 PIX RECEBIDO REM: Amigo Pix Um 14/10 1332585 379,00 379,00\n"
            "PIX ENVIADO \n"
            "DES: OUTRA PESSOA 14/10 1946358 200,00 179,00\n"
            "PIX ENVIADO \n"
            "DES: TITULAR DA CONTA 14/10 1947251 179,00 0,00\n"
        )
        pessoas_teste = [
            Pessoa(nome="Amigo 1", nome_no_pix_fatura="Amigo Pix Um"),
        ]
        parser = BradescoContaPdfParser(
            nome_titular="TITULAR DA CONTA",
            pessoas_cadastradas=pessoas_teste,
        )
        itens = parser.parse_texto(amostra)
        self.assertEqual(len(itens), 3)
        self.assertEqual(itens[0].tipo, TipoTransacao.REEMBOLSO)
        self.assertEqual(itens[0].pessoa, "Amigo 1")
        self.assertEqual(itens[0].valor, Decimal("379.00"))
        self.assertEqual(itens[1].tipo, TipoTransacao.SAIDA)
        self.assertEqual(itens[2].tipo, TipoTransacao.MOVIMENTACAO_INTERNA)
        self.assertFalse(itens[2].eh_entrada_na_conta)

    def test_parse_santander_csv_separa_salario_faturas_e_reembolsos(self) -> None:
        amostra = (
            "Extrato de conta corrente\n"
            "Data;Descrição;Detalhe;Valor;Saldo\n"
            "23/10/2026;Liquido de vencimento;Cnpj 000;R$ 4.000,00;R$ 4.100,00\n"
            "26/10/2026;Pix enviado;Banco Bradesco S A;-R$ 565,77;R$ 3.534,23\n"
            "05/10/2026;Pix enviado;Amigo Pix Dois;-R$ 576,56;R$ 74,66\n"
            "05/10/2026;Pix recebido;Amigo Pix Dois;R$ 137,50;R$ 212,16\n"
            "14/10/2026;Pix recebido;Titular da Conta;R$ 179,00;R$ 391,16\n"
            "26/10/2026;Pix enviado;Titular da Conta;-R$ 88,67;R$ 302,49\n"
        )
        pessoas_teste = [
            Pessoa(nome="Amigo 2", nome_no_pix_fatura="Amigo Pix Dois"),
        ]
        parser = SantanderExtratoCsvParser(
            nome_titular="Titular da Conta",
            pessoas_cadastradas=pessoas_teste,
        )
        itens = parser.parse_texto(amostra)
        self.assertEqual(len(itens), 6)
        self.assertEqual(itens[0].tipo, TipoTransacao.ENTRADA)
        self.assertEqual(itens[0].descricao, "Salário (Líquido de vencimento)")
        self.assertEqual(itens[1].tipo, TipoTransacao.PAGAR_FATURA)
        self.assertEqual(itens[1].conta_destino, "Bradesco Credito")
        self.assertEqual(itens[2].tipo, TipoTransacao.SAIDA)
        self.assertIsNone(itens[2].pessoa)
        self.assertEqual(itens[3].tipo, TipoTransacao.REEMBOLSO)
        self.assertEqual(itens[3].pessoa, "Amigo 2")
        self.assertEqual(itens[4].tipo, TipoTransacao.MOVIMENTACAO_INTERNA)
        self.assertTrue(itens[4].eh_entrada_na_conta)
        self.assertEqual(itens[5].tipo, TipoTransacao.MOVIMENTACAO_INTERNA)
        self.assertFalse(itens[5].eh_entrada_na_conta)

    def test_parse_santander_cartao_texto_colado(self) -> None:
        amostra = (
            "18/10 Assinatura Teste 1 R$ 137,50\n"
            "23/10 Assinatura Teste 2 R$ 149,99\n"
        )
        parser = SantanderCartaoVisionParser()
        itens = parser.parse_texto_colado(amostra, ano_referencia=2026)
        self.assertEqual(len(itens), 2)
        self.assertEqual(itens[0].mes_competencia, "2026-Outubro")
        self.assertEqual(itens[1].mes_competencia, "2026-Novembro")

    def test_parse_santander_cartoes_pdf_fechada(self) -> None:
        amostra = (
            "Detalhamento da Fatura\n"
            "Pagamento e Demais Créditos\n"
            "Compra Data Descrição Parcela R$ US$\n"
            " 25/08 PAGAMENTO DE FATURA-INTERNET -803,78\n"
            " 28/08 ESTORNO COMPRA -94,99\n"
            "Parcelamentos\n"
            "Compra Data Descrição Parcela R$ US$\n"
            "2 04/08 LOJA EXEMPLO 02/04 150,00\n"
            " 08/08 LOJA EXEMPLO B 02/03 80,00\n"
            "Despesas\n"
            "Compra Data Descrição Parcela R$ US$\n"
            " 19/08 ASSINATURA EXEMPLO 120,00\n"
            " 22/09 MP *CLUBEGIRO 210,00\n"
            "Resumo da Fatura\n"
        )
        parser = SantanderCartoesPdfParser()
        itens = parser.parse_texto(
            amostra, nome_arquivo="Fatura_102026_TESTE.PDF.pdf", ano_referencia=2026
        )
        self.assertEqual(len(itens), 4)
        self.assertEqual(itens[0].descricao, "LOJA EXEMPLO")
        self.assertEqual(itens[0].parcela_atual, 2)
        self.assertEqual(itens[0].total_parcelas, 4)
        self.assertEqual(itens[0].valor, Decimal("150.00"))
        self.assertEqual(itens[0].mes_competencia, "2026-Setembro")
        self.assertEqual(itens[1].descricao, "LOJA EXEMPLO B")
        self.assertEqual(itens[1].parcela_atual, 2)
        self.assertEqual(itens[1].total_parcelas, 3)

    def test_parse_santander_cartoes_pdf_consolidada_dois_ciclos(self) -> None:
        amostra = (
            "Detalhamento da Fatura\n"
            "Pagamento e Demais Créditos\n"
            "Compra Data Descrição Parcela R$ US$\n"
            " 26/09 PAGAMENTO DE FATURA-INTERNET -1.000,00\n"
            " 26/10 PAGAMENTO DE FATURA-INTERNET -450,00\n"
            "Parcelamentos\n"
            "Compra Data Descrição Parcela R$ US$\n"
            " 25/09 LOJA PARCELADA A 01/02 200,00\n"
            " 08/08 LOJA ENCERRADA 03/03 50,00\n"
            " 11/11 LOJA PARCELADA B 01/05 110,00\n"
            "Despesas\n"
            "Compra Data Descrição Parcela R$ US$\n"
            " 20/10 LOJA ANTERIOR 200,00\n"
            " 17/11 LOJA ATUAL 140,00\n"
            "Resumo da Fatura\n"
            "Descrição R$ US$\n"
            "Saldo Anterior 1.000,00\n"
            "(-) Total de pagamentos 1.450,00\n"
            "(=) Saldo Desta Fatura 250,00\n"
        )
        parser = SantanderCartoesPdfParser()
        itens = parser.parse_texto(
            amostra, nome_arquivo="Fatura_112026_TESTE.PDF.pdf", ano_referencia=2026
        )
        self.assertEqual(len(itens), 3)
        atual = [i for i in itens if i.mes_competencia == "2026-Novembro"]
        self.assertEqual(len(atual), 2)
        self.assertEqual(sum(i.valor for i in atual), Decimal("250.00"))
        self.assertEqual({i.descricao for i in atual}, {"LOJA PARCELADA B", "LOJA ATUAL"})

        futuros = [i for i in itens if i.mes_competencia == "2026-Dezembro"]
        self.assertEqual(len(futuros), 1)
        self.assertEqual(futuros[0].descricao_com_parcela, "LOJA PARCELADA A - Parc 02/02")
        self.assertEqual(futuros[0].valor, Decimal("200.00"))
        self.assertEqual(futuros[0].data_compra, date(2026, 12, 25))

    def test_vision_parser_desloca_competencia_parcela_fatura_aberta(self) -> None:
        from financas.parsers.santander import SantanderCartaoVisionParser

        parser = SantanderCartaoVisionParser()
        texto = (
            "21/11/2026 CINEMA SHOPPING R$ 50,00\n"
            "11/11/2026 LOJA CALCADOS 02/05 R$ 100,00\n"
        )
        itens = parser.parse_texto_colado(texto, ano_referencia=2026)
        self.assertEqual(len(itens), 2)
        self.assertEqual(itens[0].mes_competencia, "2026-Dezembro")
        self.assertEqual(itens[1].mes_competencia, "2026-Dezembro")
        self.assertEqual(itens[1].data_compra, date(2026, 12, 11))

    def test_sidecar_txt_roundtrip_editavel_e_listar_arquivos_sem_duplicidade(self) -> None:
        from pathlib import Path
        import tempfile

        from financas.cli import listar_arquivos_alvo
        from financas.domain.models import LancamentoTransacao
        from financas.parsers.santander import SantanderCartaoVisionParser

        parser = SantanderCartaoVisionParser()
        with tempfile.TemporaryDirectory() as tmp_dir:
            pasta = Path(tmp_dir)
            img_path = pasta / "fatura_print.jpg"
            img_path.write_bytes(b"img")
            avulso_path = pasta / "avulso.txt"
            avulso_path.write_text("05/12/2026 LOJA TESTE R$ 10,00\n", encoding="utf-8")

            lancs = [
                LancamentoTransacao.criar_saida_classificada(
                    descricao="LOJA_TRANSPORTE",
                    valor=Decimal("25.90"),
                    data_compra=date(2026, 12, 11),
                    mes_competencia="2026-Dezembro",
                    conta_ou_cartao="Santander Credito",
                    categoria="Transporte Privado",
                    incerto=False,
                ),
                LancamentoTransacao.criar_saida_classificada(
                    descricao="LOJA PARC",
                    valor=Decimal("100.00"),
                    data_compra=date(2026, 12, 12),
                    mes_competencia="2026-Dezembro",
                    conta_ou_cartao="Santander Credito",
                    categoria="Roupa",
                    incerto=False,
                    parcela_atual=1,
                    total_parcelas=3,
                ),
            ]
            sidecar = parser.salvar_sidecar_txt(img_path, lancs)
            self.assertIsNotNone(sidecar)
            assert sidecar is not None
            self.assertTrue(sidecar.is_file())

            # Edita categoria e uso manualmente na primeira linha e verifica round-trip
            conteudo_orig = sidecar.read_text(encoding="utf-8")
            conteudo_editado = conteudo_orig.replace(
                "| Transporte Privado | Nao essencial", "| Viagem | Essencial"
            )
            sidecar.write_text(conteudo_editado, encoding="utf-8")

            reextraidos = parser.parse_arquivo(img_path)
            self.assertEqual(len(reextraidos), 2)
            self.assertEqual(reextraidos[0].categoria, "Viagem")
            self.assertEqual(reextraidos[0].uso_dinheiro, "Essencial")
            self.assertEqual(reextraidos[1].descricao_com_parcela, "LOJA PARC - Parc 01/03")
            self.assertEqual(reextraidos[1].categoria, "Roupa")
            self.assertEqual(reextraidos[1].uso_dinheiro, "Nao essencial")

            # listar_arquivos_alvo ignora o sidecar pareado e mantem o avulso
            alvos = listar_arquivos_alvo(pasta)
            self.assertEqual(alvos, [avulso_path, img_path])

    def test_parse_santander_csv_respeita_virada_dia_25_exceto_pagar_fatura(self) -> None:
        amostra = (
            "Extrato de conta corrente\n"
            "Data;Descrição;Detalhe;Valor;Saldo\n"
            "24/11/2026;Pix enviado;Padaria;-R$ 20,00;R$ 1.000,00\n"
            "25/11/2026;Liquido de vencimento;Empresa X;R$ 3.700,00;R$ 4.700,00\n"
            "25/11/2026;Pagamento cartao credito;Santander;-R$ 1.400,00;R$ 3.300,00\n"
            "26/11/2026;Pix enviado;Condominio;-R$ 214,00;R$ 3.086,00\n"
            "25/12/2026;Pix enviado;Titular da Conta;-R$ 100,00;R$ 2.986,00\n"
            "28/12/2026;Pix recebido;Amigo Pix Dois;R$ 137,50;R$ 3.123,50\n"
        )
        pessoas_teste = [Pessoa(nome="Amigo 2", nome_no_pix_fatura="Amigo Pix Dois")]
        parser = SantanderExtratoCsvParser(
            nome_titular="Titular da Conta",
            pessoas_cadastradas=pessoas_teste,
        )
        itens = parser.parse_texto(amostra)
        self.assertEqual(len(itens), 6)
        self.assertEqual(itens[0].mes_competencia, "2026-Novembro")
        self.assertEqual(itens[1].mes_competencia, "2026-Dezembro")
        self.assertEqual(itens[2].tipo, TipoTransacao.PAGAR_FATURA)
        self.assertEqual(itens[2].mes_competencia, "2026-Novembro")
        self.assertEqual(itens[3].mes_competencia, "2026-Dezembro")
        self.assertEqual(itens[4].mes_competencia, "2027-Janeiro")
        self.assertEqual(itens[5].tipo, TipoTransacao.REEMBOLSO)
        self.assertEqual(itens[5].mes_competencia, "2027-Janeiro")

    def test_parse_bradesco_conta_respeita_virada_dia_25(self) -> None:
        amostra = (
            "26/11/2026 PIX ENVIADO DES: LOJA TESTE 26/11 123456 50,00 100,00\n"
        )
        parser = BradescoContaPdfParser(nome_titular="TITULAR DA CONTA")
        itens = parser.parse_texto(amostra)
        self.assertEqual(len(itens), 1)
        self.assertEqual(itens[0].data_compra, date(2026, 11, 26))
        self.assertEqual(itens[0].mes_competencia, "2026-Dezembro")


if __name__ == "__main__":
    unittest.main()
