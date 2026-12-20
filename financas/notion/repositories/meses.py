"""Repositório de meses de competência e fórmulas do painel no Notion."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
import logging
from typing import Any

from financas.domain.billing import competencia_ciclo_atual, formatar_mes_competencia
from financas.notion.builders import (
    NotionParser,
    NotionPropertyBuilder as Prop,
    NotionSchemaBuilder as Schema,
)
from financas.notion.client import NotionClient
from financas.notion.repositories.base import BaseNotionRepository
from financas.notion.schema import ColunasMeses

logger = logging.getLogger(__name__)


class MesesRepository(BaseNotionRepository):
    """Gerencia páginas e propriedades da tabela `Meses`."""

    def __init__(self, client: NotionClient, database_id: str) -> None:
        super().__init__(client)
        self._database_id = database_id
        self._mapa_meses: dict[str, str] | None = None

    @property
    def meses_por_nome(self) -> dict[str, str]:
        if self._mapa_meses is None:
            self._mapa_meses = self._carregar_mapa_titulo_id(self._database_id)
        return self._mapa_meses

    def id_mes(self, label: str) -> str:
        chave = label.strip()
        if chave not in self.meses_por_nome:
            raise KeyError(f"Mês '{chave}' não cadastrado na tabela Meses.")
        return self.meses_por_nome[chave]

    def obter_resumo_mes(self, mes_label: str) -> dict[str, Decimal]:
        """Consulta os valores consolidados e faturas de um mês na tabela `Meses`."""
        mes_id = self.id_mes(mes_label)
        pagina = self._client.request("GET", f"/pages/{mes_id}")
        zero = Decimal("0.00")
        return {
            "meus_gastos": NotionParser.prop_decimal(pagina, "Meus Gastos") or zero,
            "saldo_livre": NotionParser.prop_decimal(pagina, "Saldo Livre Real") or zero,
            "meta_mensal": NotionParser.prop_decimal(pagina, "Meta Mensal") or zero,
            "receita": NotionParser.prop_decimal(pagina, "Receita") or zero,
            "salario_base": NotionParser.prop_decimal(pagina, "Salário Base") or zero,
            "bonus": NotionParser.prop_decimal(pagina, "Bônus") or zero,
            "fatura_santander": NotionParser.prop_decimal(pagina, "Fatura Santander") or zero,
            "fatura_bradesco": NotionParser.prop_decimal(pagina, "Fatura Bradesco") or zero,
            "fatura_inter": NotionParser.prop_decimal(pagina, "Fatura Inter") or zero,
            "total_faturas_cartoes": NotionParser.prop_decimal(pagina, "Total Faturas Cartões") or zero,
            "total_parcelado_mes": NotionParser.prop_decimal(pagina, "Total Parcelado no Mês") or zero,
            "aportes_mes": NotionParser.prop_decimal(pagina, ColunasMeses.APORTES_MES) or zero,
            "taxa_poupanca": NotionParser.prop_decimal_raw(pagina, "Taxa de Poupança (%)") or zero,
        }

    def garantir_mes(self, ano: int, mes: int) -> tuple[str, bool]:
        """Garante que o mês `(ano, mes)` exista na tabela Meses.

        Retorna `(page_id, criado_agora)`.
        """
        label = formatar_mes_competencia(ano, mes)
        if label in self.meses_por_nome:
            return self.meses_por_nome[label], False

        nova_pagina = self._client.create_page(
            database_id=self._database_id,
            properties={
                ColunasMeses.NOME: Prop.title(label),
                ColunasMeses.MES_DATA: Prop.date_iso(f"{ano:04d}-{mes:02d}-01"),
            },
        )
        page_id = NotionParser.normalize_id(nova_pagina["id"])
        self._client.update_page(
            page_id=nova_pagina["id"],
            properties={ColunasMeses.AUTO_RELACAO: Prop.relation(nova_pagina["id"])},
        )
        self.meses_por_nome[label] = page_id
        logger.info("Criado mês de competência '%s' (id=%s) no Notion.", label, page_id)
        return page_id, True

    def sincronizar_mes_vigente(
        self,
        data_referencia: date | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Marca `Mês Vigente? = True` apenas no mês do ciclo atual e desmarca os demais."""
        hoje = data_referencia or date.today()
        ano, mes = competencia_ciclo_atual(hoje)
        mes_alvo = formatar_mes_competencia(ano, mes)

        db_schema = self._client.get_database(self._database_id)
        props = db_schema.get("properties", {})
        if ColunasMeses.MES_VIGENTE not in props and not dry_run:
            self._client.update_database(
                self._database_id,
                {"properties": {ColunasMeses.MES_VIGENTE: Schema.checkbox()}},
            )

        if not dry_run:
            self.garantir_mes(ano, mes)

        paginas = self._client.query_database(self._database_id)
        marcados: list[str] = []
        desmarcados: list[str] = []

        for pagina in paginas:
            titulo = NotionParser.page_title(pagina)
            atual = NotionParser.prop_checkbox(pagina, ColunasMeses.MES_VIGENTE)
            esperado = titulo == mes_alvo
            if atual == esperado:
                continue
            if not dry_run:
                self._client.update_page(
                    page_id=pagina["id"],
                    properties={ColunasMeses.MES_VIGENTE: Prop.checkbox(esperado)},
                )
            if esperado:
                marcados.append(titulo)
            else:
                desmarcados.append(titulo)

        return {
            "mes_vigente": mes_alvo,
            "marcados": marcados,
            "desmarcados": desmarcados,
        }
