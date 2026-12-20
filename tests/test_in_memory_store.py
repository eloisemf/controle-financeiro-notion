"""Testes ponta a ponta usando `InMemoryLedgerStore` e testes do `NotionSchemaProvisioner`."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
import unittest
from unittest.mock import MagicMock

from financas.config import AppConfig, NotionDatabaseIds
from financas.domain.models import (
    GastoFixo,
    LancamentoTransacao,
    Periodicidade,
    Pessoa,
    Recorrencia,
    StatusTransacao,
    TipoTransacao,
)
from financas.notion.provisioner import NotionSchemaProvisioner
from financas.services.fixed_expenses import GastosFixosService
from financas.services.ingestion import FaturaIngestionService
from financas.services.ledger import LedgerMutationService
from financas.storage import InMemoryLedgerStore, LedgerStore


class TestInMemoryLedgerStoreEndToEnd(unittest.TestCase):
    """Exercita fluxos reais de domínio sem construir JSON cru do Notion."""

    def setUp(self) -> None:
        self.config = AppConfig(notion_token="fake", databases=NotionDatabaseIds())
        self.store = InMemoryLedgerStore(
            categorias={
                "Streamings": "cat-streamings",
                "Sapato": "cat-sapato",
                "Casa & Cozinha": "cat-casa",
            },
            pessoas=[Pessoa(nome="Aloisio", nome_no_pix_fatura="Aloisio")],
            gastos_fixos=[
                GastoFixo(
                    nome="Spotify",
                    nome_na_fatura="spotify",
                    valor_meu=Decimal("10.89"),
                    valor_cobrado=Decimal("10.89"),
                    categoria="Streamings",
                    periodicidade=Periodicidade.MENSAL,
                    ativo=True,
                    pago_com="Santander Credito",
                    dia_cobranca=17,
                    uso_dinheiro="Nao essencial",
                )
            ],
        )

    def test_in_memory_store_satisfaz_protocolo_ledger_store(self) -> None:
        self.assertIsInstance(self.store, LedgerStore)

    def test_fluxo_completo_fixos_para_ingestao_com_parcelas_e_idempotencia(self) -> None:
        fixos_svc = GastosFixosService(client=None, config=self.config, repos=self.store)
        rel_fix_1 = fixos_svc.lancar_previstos_do_mes(2026, 12)
        self.assertEqual(len(rel_fix_1.previstos_criados), 1)
        ativos_pos_fixo = self.store.transacoes.listar_ativos()
        self.assertEqual(len(ativos_pos_fixo), 1)
        spotify_id, spotify_prev = ativos_pos_fixo[0]
        self.assertEqual(spotify_prev.status, StatusTransacao.PREVISTO)

        # Reexecução de gastos fixos é 100% idempotente
        rel_fix_2 = fixos_svc.lancar_previstos_do_mes(2026, 12)
        self.assertEqual(len(rel_fix_2.previstos_criados), 0)
        self.assertEqual(len(self.store.transacoes.listar_ativos()), 1)

        # Importação de fatura concilia Spotify (Previsto -> Realizado) e projeta compra parcelada 3x
        ingest_svc = FaturaIngestionService(client=None, config=self.config, repos=self.store)
        spotify_fatura = LancamentoTransacao(
            descricao="SPOTIFY*BRASIL",
            valor=Decimal("10.89"),
            data_compra=date(2026, 12, 17),
            mes_competencia="2026-Dezembro",
            tipo=TipoTransacao.SAIDA,
            categoria="Streamings",
            conta_ou_cartao="Santander Credito",
        )
        tenis_1_3 = LancamentoTransacao(
            descricao="LOJA TENIS",
            valor=Decimal("100.00"),
            data_compra=date(2026, 12, 10),
            mes_competencia="2026-Dezembro",
            tipo=TipoTransacao.SAIDA,
            categoria="Sapato",
            conta_ou_cartao="Santander Credito",
            parcela_atual=1,
            total_parcelas=3,
        )

        rel_ing_1 = ingest_svc.importar_lancamentos([spotify_fatura, tenis_1_3])
        self.assertEqual(len(rel_ing_1.conciliados_previsto_para_realizado), 1)
        self.assertEqual(rel_ing_1.parcelas_futuras_projetadas, 2)
        self.assertEqual(len(rel_ing_1.gravados), 3)

        # Spotify manteve o mesmo page_id e virou Realizado
        self.assertEqual(self.store.transacoes.itens[spotify_id].status, StatusTransacao.REALIZADO)
        # 1 Spotify + 3 parcelas do tênis = 4 transações ativas
        self.assertEqual(len(self.store.transacoes.listar_ativos()), 4)
        # 1 registro mestre criado em parcelas
        self.assertEqual(len(self.store.parcelas.registros), 1)

        # Reimportar a mesma fatura não cria duplicatas
        rel_ing_2 = ingest_svc.importar_lancamentos([spotify_fatura, tenis_1_3])
        self.assertFalse(rel_ing_2.tem_alteracoes)
        self.assertEqual(len(self.store.transacoes.listar_ativos()), 4)

    def test_fluxo_completo_ledger_mutation_service_in_memory(self) -> None:
        ledger = LedgerMutationService(repos=self.store)

        # Despesa parcelada em 3x
        res_desp = ledger.registrar_despesa(
            LancamentoTransacao(
                descricao="Cafeteira",
                valor=Decimal("120.00"),
                data_compra=date(2026, 12, 5),
                mes_competencia="2026-Dezembro",
                tipo=TipoTransacao.SAIDA,
                categoria="Casa & Cozinha",
                conta_ou_cartao="Santander Credito",
                parcela_atual=1,
                total_parcelas=3,
            )
        )
        self.assertTrue(res_desp.vinculado_parcelas)
        self.assertEqual(len(res_desp.parcelas_futuras), 2)
        self.assertEqual(len(self.store.parcelas.registros), 1)

        # Salário e pagamento de fatura
        res_sal = ledger.registrar_salario(
            valor=Decimal("3716.73"),
            mes_competencia="2027-Janeiro",
            data_referencia=date(2026, 12, 18),
        )
        self.assertEqual(self.store.transacoes.itens[res_sal.page_id].tipo, TipoTransacao.ENTRADA)
        self.assertEqual(self.store.transacoes.itens[res_sal.page_id].recorrencia, Recorrencia.FIXO)

        res_pf = ledger.registrar_pagamento_fatura(
            cartao="Santander Credito",
            valor=Decimal("2479.48"),
            mes_competencia="2027-Janeiro",
            data_referencia=date(2026, 12, 19),
        )
        self.assertEqual(
            self.store.transacoes.itens[res_pf.page_id].tipo, TipoTransacao.PAGAR_FATURA
        )

        # Confirmação de previsto por termo
        self.store.transacoes.criar_lancamento(
            LancamentoTransacao(
                descricao="Condomínio SP",
                valor=Decimal("250.00"),
                data_compra=date(2026, 12, 26),
                mes_competencia="2026-Dezembro",
                tipo=TipoTransacao.SAIDA,
                categoria="Casa & Cozinha",
                conta_ou_cartao="Santander Conta",
                status=StatusTransacao.PREVISTO,
            )
        )
        conf = ledger.confirmar_previsto_por_termo("condominio")
        self.assertIsNotNone(conf)
        assert conf is not None
        self.assertEqual(self.store.transacoes.itens[conf.page_id].status, StatusTransacao.REALIZADO)

        # Exclusão lógica arquiva o lançamento
        ledger.excluir_lancamento(conf.page_id)
        self.assertIn(conf.page_id, self.store.transacoes.arquivados)
        self.assertEqual(
            len(self.store.transacoes.listar_ativos()),
            3 + 1 + 1,  # 3 parcelas + salário + pagamento fatura
        )


class TestNotionSchemaProvisioner(unittest.TestCase):
    """Garante que migração de schema está isolada dos repositórios de runtime."""

    def test_garantir_colunas_conciliacao_cria_faltantes_e_reembolso(self) -> None:
        mock_client = MagicMock()
        mock_client.get_database.return_value = {
            "properties": {
                "Tipo Transação": {
                    "type": "select",
                    "select": {"options": [{"name": "Saida", "color": "red"}]},
                }
            }
        }
        prov = NotionSchemaProvisioner(mock_client, NotionDatabaseIds(transacoes="db-tx"))

        alteradas = prov.garantir_colunas_conciliacao(
            gastos_fixos_db_id="db-gf", pessoas_db_id="db-pessoas"
        )

        self.assertIn("Status", alteradas)
        self.assertIn("Gasto Fixo", alteradas)
        self.assertIn("Valor a receber", alteradas)
        self.assertIn("Pessoa", alteradas)
        self.assertIn("Valor Líquido (Meu)", alteradas)
        self.assertIn("Tipo Transação (Reembolso)", alteradas)
        mock_client.update_database.assert_called_once()

    def test_garantir_colunas_conciliacao_nao_chama_update_quando_completo(self) -> None:
        mock_client = MagicMock()
        mock_client.get_database.return_value = {
            "properties": {
                "Status": {"select": {}},
                "Gasto Fixo": {"relation": {}},
                "Valor a receber": {"number": {}},
                "Pessoa": {"relation": {}},
                "Valor Líquido (Meu)": {"formula": {}},
                "Tipo Transação": {
                    "type": "select",
                    "select": {"options": [{"name": "Reembolso", "color": "purple"}]},
                },
            }
        }
        prov = NotionSchemaProvisioner(mock_client, NotionDatabaseIds(transacoes="db-tx"))
        self.assertEqual(prov.garantir_colunas_conciliacao("db-gf", "db-pessoas"), [])
        mock_client.update_database.assert_not_called()

    def test_verificar_formulas_faltantes_detecta_cartoes_ativos(self) -> None:
        mock_client = MagicMock()
        mock_client.get_database.return_value = {
            "properties": {
                "Fatura Santander": {"formula": {}},
                "Pix/Débito": {"formula": {}},
            }
        }
        prov = NotionSchemaProvisioner(mock_client, NotionDatabaseIds(meses="db-meses"))
        cfg = AppConfig(notion_token="fake")

        faltantes = prov.verificar_formulas_faltantes(cfg.cartoes)
        self.assertNotIn("Fatura Santander", faltantes)
        self.assertIn("Fatura Bradesco", faltantes)
        self.assertIn("Fatura Inter", faltantes)
        self.assertIn("Gastos fixos", faltantes)
        self.assertIn("Fixos previstos", faltantes)


if __name__ == "__main__":
    unittest.main()
