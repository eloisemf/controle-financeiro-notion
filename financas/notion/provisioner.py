"""Provisionamento e migração de schema das databases do Notion (separado do CRUD de runtime)."""

from __future__ import annotations

from typing import Any

from financas.config import NotionDatabaseIds
from financas.domain.models import CartaoConfig, TipoTransacao, normalizar_texto_chave
from financas.notion.builders import NotionSchemaBuilder as Schema
from financas.notion.client import NotionClient
from financas.notion.schema import ColunasMeses, ColunasTransacoes


class NotionSchemaProvisioner:
    """Gerencia criação/verificação de colunas e fórmulas nas databases do Notion."""

    FORMULAS_BASE: dict[str, str] = {
        "Pix/Débito": (
            f'prop("{ColunasMeses.TRANSACOES}").filter(current.prop("{ColunasTransacoes.TIPO_TRANSACAO}") == "Saida" '
            f'and current.prop("{ColunasTransacoes.SAIDA_DE}").first().prop("Tipo") == "Conta (Débito e Pix)")'
            f'.map(current.prop("{ColunasTransacoes.VALOR}")).sum()'
        ),
        "Gastos fixos": (
            f'prop("{ColunasMeses.TRANSACOES}").filter(current.prop("{ColunasTransacoes.TIPO_TRANSACAO}") == "Saida" '
            f'and current.prop("{ColunasTransacoes.RECORRENCIA}") == "Fixo")'
            f'.map(current.prop("{ColunasTransacoes.VALOR}")).sum()'
        ),
        "Fixos previstos": (
            f'prop("{ColunasMeses.TRANSACOES}").filter(current.prop("{ColunasTransacoes.TIPO_TRANSACAO}") == "Saida" '
            f'and current.prop("{ColunasTransacoes.STATUS}") == "Previsto")'
            f'.map(current.prop("{ColunasTransacoes.VALOR}")).sum()'
        ),
    }

    FORMULAS_ANALITICAS: dict[str, str] = {
        "Total Faturas Cartões": (
            'prop("Fatura Santander") + prop("Fatura Bradesco") + prop("Fatura Inter")'
        ),
        "Taxa de Poupança (%)": (
            'let(salario, if(empty(prop("Salário Base")), 0, prop("Salário Base")), '
            'let(bonus, if(empty(prop("Bônus")), 0, prop("Bônus")), '
            'let(rendaTotal, (if(prop("Receita") > 0, prop("Receita"), salario)) + bonus, '
            'if(rendaTotal <= 0, toNumber(""), round(((rendaTotal - prop("Meus Gastos")) / rendaTotal) * 10000) / 10000))))'
        ),
    }

    def __init__(self, client: NotionClient, databases: NotionDatabaseIds) -> None:
        self._client = client
        self._databases = databases

    @classmethod
    def gerar_formulas_painel(
        cls, cartoes: dict[str, CartaoConfig] | None = None
    ) -> dict[str, str]:
        """Gera dinamicamente o mapa de fórmulas do painel a partir dos cartões ativos."""
        formulas: dict[str, str] = {}
        if cartoes:
            for nome_cartao, cfg in cartoes.items():
                if not cfg.ativo:
                    continue
                curto = nome_cartao.split()[0]
                chave = f"Fatura {curto}"
                if chave in formulas:
                    continue
                formulas[chave] = (
                    f'prop("{ColunasMeses.TRANSACOES}").filter(current.prop("{ColunasTransacoes.TIPO_TRANSACAO}") == "Saida" '
                    f'and current.prop("{ColunasTransacoes.SAIDA_DE}").first().prop("Name") == "{nome_cartao}")'
                    f'.map(current.prop("{ColunasTransacoes.VALOR}")).sum()'
                )
        formulas.update(cls.FORMULAS_BASE)
        return formulas

    def garantir_colunas_conciliacao(
        self, gastos_fixos_db_id: str, pessoas_db_id: str | None = None
    ) -> list[str]:
        """Garante que `Status`, `Gasto Fixo`, `Pessoa`, `Valor a receber` e a opção `Reembolso` existam em `Transações`."""
        schema = self._client.get_database(self._databases.transacoes)
        existentes = schema.get("properties", {})
        novas: dict[str, Any] = {}
        alteradas: list[str] = []

        if ColunasTransacoes.STATUS not in existentes:
            novas[ColunasTransacoes.STATUS] = Schema.select([("Previsto", "yellow"), ("Realizado", "green")])
            alteradas.append(ColunasTransacoes.STATUS)
        if ColunasTransacoes.GASTO_FIXO not in existentes:
            novas[ColunasTransacoes.GASTO_FIXO] = Schema.relation_dual(gastos_fixos_db_id)
            alteradas.append(ColunasTransacoes.GASTO_FIXO)
        if ColunasTransacoes.VALOR_A_RECEBER not in existentes:
            novas[ColunasTransacoes.VALOR_A_RECEBER] = Schema.number("real")
            alteradas.append(ColunasTransacoes.VALOR_A_RECEBER)
        if pessoas_db_id and ColunasTransacoes.PESSOA not in existentes:
            novas[ColunasTransacoes.PESSOA] = Schema.relation_dual(pessoas_db_id)
            alteradas.append(ColunasTransacoes.PESSOA)
        if "Valor Líquido (Meu)" not in existentes:
            novas["Valor Líquido (Meu)"] = {
                "formula": {
                    "expression": (
                        f'if(prop("{ColunasTransacoes.TIPO_TRANSACAO}") != "Saida", 0, '
                        f'if(prop("{ColunasTransacoes.PESSOA}").empty(), prop("{ColunasTransacoes.VALOR}"), '
                        f'prop("{ColunasTransacoes.VALOR}") - if(prop("{ColunasTransacoes.VALOR_A_RECEBER}") > 0, '
                        f'prop("{ColunasTransacoes.VALOR_A_RECEBER}"), prop("{ColunasTransacoes.VALOR}"))))'
                    )
                }
            }
            alteradas.append("Valor Líquido (Meu)")

        prop_tipo = existentes.get(ColunasTransacoes.TIPO_TRANSACAO, {})
        if prop_tipo.get("type") == "select":
            opcoes_atuais = prop_tipo.get("select", {}).get("options", [])
            nomes_opcoes = {o.get("name") for o in opcoes_atuais}
            if TipoTransacao.REEMBOLSO.value not in nomes_opcoes:
                opcoes_preservadas = [
                    {"name": o["name"], "color": o.get("color", "default")}
                    for o in opcoes_atuais
                    if o.get("name")
                ]
                opcoes_preservadas.append(
                    {"name": TipoTransacao.REEMBOLSO.value, "color": "purple"}
                )
                novas[ColunasTransacoes.TIPO_TRANSACAO] = {"select": {"options": opcoes_preservadas}}
                alteradas.append(f"{ColunasTransacoes.TIPO_TRANSACAO} (Reembolso)")

        if novas:
            self._client.update_database(self._databases.transacoes, {"properties": novas})
        return alteradas

    def verificar_formulas_faltantes(
        self, cartoes: dict[str, CartaoConfig] | None = None
    ) -> list[str]:
        db_schema = self._client.get_database(self._databases.meses)
        existentes_norm = {
            normalizar_texto_chave(nome) for nome in db_schema.get("properties", {}).keys()
        }
        formulas = self.gerar_formulas_painel(cartoes)
        return [
            nome
            for nome in formulas
            if normalizar_texto_chave(nome) not in existentes_norm
        ]

    def garantir_formulas_analiticas(self) -> list[str]:
        """Cria na tabela `Meses` as fórmulas analíticas que ainda não existam."""
        db_schema = self._client.get_database(self._databases.meses)
        existentes_norm = {
            normalizar_texto_chave(nome) for nome in db_schema.get("properties", {}).keys()
        }
        novas: dict[str, dict[str, dict[str, str]]] = {}
        criadas: list[str] = []
        for nome, expr in self.FORMULAS_ANALITICAS.items():
            if normalizar_texto_chave(nome) not in existentes_norm:
                novas[nome] = {"formula": {"expression": expr}}
                criadas.append(nome)
        if novas:
            self._client.update_database(self._databases.meses, {"properties": novas})
        return criadas
