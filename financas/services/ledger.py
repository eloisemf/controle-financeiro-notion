"""Serviço de mutações do ledger financeiro (transações, parcelas, confirmações e aportes).

Centraliza as invariantes de gravação no Notion para que adaptadores (Telegram, CLI,
testes) cruzem uma única interface estreita em vez de orquestrar múltiplos repositórios.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal

from financas.domain.billing import CalculadoraFatura, parse_mes_competencia
from financas.domain.models import (
    LancamentoTransacao,
    Recorrencia,
    StatusTransacao,
    TipoTransacao,
)
from financas.notion.repositories import NotionRepositories
from financas.services.investments import InvestimentosService


@dataclass(frozen=True)
class ResultadoDespesa:
    """Resultado do registro de uma despesa (única ou parcelada)."""

    page_id: str
    lancamento: LancamentoTransacao
    parcelas_futuras: tuple[LancamentoTransacao, ...]
    vinculado_parcelas: bool


@dataclass(frozen=True)
class ResultadoLancamentoSimples:
    """Resultado de um lançamento unitário (reembolso, salário ou pagamento de fatura)."""

    page_id: str
    lancamento: LancamentoTransacao


@dataclass(frozen=True)
class ResultadoAporte:
    """Resultado do registro de um aporte (saída na conta + registro de investimento)."""

    transacao_page_id: str
    lancamento: LancamentoTransacao
    ativo_id: str
    ativo_nome: str


@dataclass(frozen=True)
class ResultadoConfirmacao:
    """Resultado da confirmação de um gasto previsto para `Realizado`."""

    page_id: str
    descricao: str
    valor: Decimal


class LedgerMutationService:
    """Concentra todas as mutações de escrita e invariantes do ledger no Notion."""

    def __init__(
        self,
        repos: NotionRepositories,
        calculadora: CalculadoraFatura | None = None,
        invest_service: InvestimentosService | None = None,
    ) -> None:
        self._repos = repos
        self._calc = calculadora or CalculadoraFatura()
        self._invest_service = invest_service

    def resolver_categoria_no_catalogo(self, categoria_informada: str) -> str | None:
        """Resolve o nome oficial de uma categoria cadastrada no Notion (ou `None`)."""
        try:
            cat_id = self._repos.catalogo.id_categoria(categoria_informada)
            return self._repos.catalogo.nome_categoria_por_id(cat_id)
        except KeyError:
            return None

    def resolver_pessoa(self, nome_informado: str) -> str | None:
        """Resolve o nome oficial de uma pessoa na base `Pessoas` do Notion (ou `None`)."""
        if self._repos.pessoas is None:
            return None
        return self._repos.pessoas.resolver_nome_pessoa(nome_informado)

    def registrar_despesa(
        self,
        lancamento: LancamentoTransacao,
        *,
        dry_run: bool = False,
    ) -> ResultadoDespesa:
        """Registra uma despesa, garantindo competência, vínculo de parcela e projeção futura."""
        futuras = (
            self._calc.projetar_parcelas_futuras(lancamento)
            if lancamento.eh_parcelado
            else []
        )
        if dry_run:
            return ResultadoDespesa(
                page_id="dry-run-id",
                lancamento=lancamento,
                parcelas_futuras=tuple(futuras),
                vinculado_parcelas=False,
            )

        ano_l, mes_l = parse_mes_competencia(lancamento.mes_competencia)
        self._repos.meses.garantir_mes(ano_l, mes_l)

        vinculado_parcelas = False
        if lancamento.eh_parcelado and self._repos.parcelas is not None:
            parcela_mestre_id = self._repos.parcelas.garantir_parcela(lancamento)
            if parcela_mestre_id:
                lancamento = replace(lancamento, compra_parcelada_id=parcela_mestre_id)
                futuras = [
                    replace(f, compra_parcelada_id=parcela_mestre_id) for f in futuras
                ]
                vinculado_parcelas = True

        page_id = self._repos.transacoes.criar_lancamento(lancamento)
        for parc_futura in futuras:
            ano_f, mes_f = parse_mes_competencia(parc_futura.mes_competencia)
            self._repos.meses.garantir_mes(ano_f, mes_f)
            self._repos.transacoes.criar_lancamento(parc_futura)

        return ResultadoDespesa(
            page_id=page_id,
            lancamento=lancamento,
            parcelas_futuras=tuple(futuras),
            vinculado_parcelas=vinculado_parcelas,
        )

    def registrar_reembolso(
        self,
        lancamento: LancamentoTransacao,
        *,
        dry_run: bool = False,
    ) -> ResultadoLancamentoSimples:
        """Garante o mês de competência e grava um lançamento de reembolso."""
        if dry_run:
            return ResultadoLancamentoSimples(page_id="dry-run-id", lancamento=lancamento)

        ano_r, mes_r = parse_mes_competencia(lancamento.mes_competencia)
        self._repos.meses.garantir_mes(ano_r, mes_r)
        page_id = self._repos.transacoes.criar_lancamento(lancamento)
        return ResultadoLancamentoSimples(page_id=page_id, lancamento=lancamento)

    def registrar_aporte(
        self,
        lancamento: LancamentoTransacao,
        *,
        ativo_id: str,
        ativo_nome: str,
        quantidade: Decimal | None = None,
        dry_run: bool = False,
    ) -> ResultadoAporte:
        """Debita a conta via `Transações` e registra o aporte em `Aportes & Investimentos`."""
        if self._invest_service is None:
            raise RuntimeError("InvestimentosService não configurado no LedgerMutationService.")

        if dry_run:
            return ResultadoAporte(
                transacao_page_id="dry-run-tx-id",
                lancamento=lancamento,
                ativo_id=ativo_id,
                ativo_nome=ativo_nome,
            )

        ano_a, mes_a = parse_mes_competencia(lancamento.mes_competencia)
        self._repos.meses.garantir_mes(ano_a, mes_a)
        tx_page_id = self._repos.transacoes.criar_lancamento(lancamento)
        self._invest_service.registrar_aporte(
            ativo_id=ativo_id,
            ativo_nome=ativo_nome,
            valor_total=lancamento.valor,
            data_aporte=lancamento.data_compra,
            quantidade=quantidade,
            dry_run=False,
        )
        return ResultadoAporte(
            transacao_page_id=tx_page_id,
            lancamento=lancamento,
            ativo_id=ativo_id,
            ativo_nome=ativo_nome,
        )

    def registrar_salario(
        self,
        *,
        valor: Decimal,
        mes_competencia: str,
        conta: str = "Santander Conta",
        data_referencia: date | None = None,
        dry_run: bool = False,
    ) -> ResultadoLancamentoSimples:
        """Registra entrada de salário (`TipoTransacao.ENTRADA`, `Recorrencia.FIXO`)."""
        lancamento = LancamentoTransacao(
            descricao="Salário",
            valor=valor,
            data_compra=data_referencia or date.today(),
            mes_competencia=mes_competencia,
            tipo=TipoTransacao.ENTRADA,
            categoria="",
            conta_ou_cartao=conta,
            recorrencia=Recorrencia.FIXO,
            status=StatusTransacao.REALIZADO,
            eh_entrada_na_conta=True,
        )
        if dry_run:
            return ResultadoLancamentoSimples(page_id="dry-run-id", lancamento=lancamento)

        ano_comp, mes_comp_num = parse_mes_competencia(mes_competencia)
        self._repos.meses.garantir_mes(ano_comp, mes_comp_num)
        page_id = self._repos.transacoes.criar_lancamento(lancamento)
        return ResultadoLancamentoSimples(page_id=page_id, lancamento=lancamento)

    def registrar_pagamento_fatura(
        self,
        *,
        cartao: str,
        valor: Decimal,
        mes_competencia: str,
        conta_origem: str = "Santander Conta",
        data_referencia: date | None = None,
        dry_run: bool = False,
    ) -> ResultadoLancamentoSimples:
        """Registra pagamento de fatura debitando `conta_origem` e creditando `cartao`."""
        lancamento = LancamentoTransacao(
            descricao=f"Pagamento Fatura {cartao}",
            valor=valor,
            data_compra=data_referencia or date.today(),
            mes_competencia=mes_competencia,
            tipo=TipoTransacao.PAGAR_FATURA,
            categoria="",
            conta_ou_cartao=conta_origem,
            conta_destino=cartao,
            recorrencia=Recorrencia.NAO_RECORRENTE,
            status=StatusTransacao.REALIZADO,
        )
        if dry_run:
            return ResultadoLancamentoSimples(page_id="dry-run-id", lancamento=lancamento)

        ano_m, mes_m = parse_mes_competencia(mes_competencia)
        self._repos.meses.garantir_mes(ano_m, mes_m)
        page_id = self._repos.transacoes.criar_lancamento(lancamento)
        return ResultadoLancamentoSimples(page_id=page_id, lancamento=lancamento)

    def confirmar_previsto_por_id(
        self,
        page_id: str,
        *,
        dry_run: bool = False,
    ) -> None:
        """Altera o status de um gasto previsto para `Realizado` pelo `page_id`."""
        if not dry_run:
            self._repos.transacoes.marcar_como_realizado(page_id)

    def confirmar_previsto_por_termo(
        self,
        termo: str,
        *,
        dry_run: bool = False,
    ) -> ResultadoConfirmacao | None:
        """Localiza um gasto previsto pelo nome e altera o status para `Realizado`."""
        encontrado = self._repos.transacoes.buscar_previsto_por_nome(termo)
        if not encontrado:
            return None
        if not dry_run:
            self._repos.transacoes.marcar_como_realizado(encontrado["page_id"])
        return ResultadoConfirmacao(
            page_id=encontrado["page_id"],
            descricao=encontrado["descricao"],
            valor=encontrado["valor"],
        )

    def excluir_lancamento(
        self,
        page_id: str,
        *,
        dry_run: bool = False,
    ) -> None:
        """Move um lançamento para a lixeira do Notion."""
        if not dry_run:
            self._repos.transacoes.excluir_lancamento(page_id)
