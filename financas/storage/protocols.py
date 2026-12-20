"""Contratos (Protocols) do seam de armazenamento `LedgerStore`.

Permite que serviços de aplicação (`LedgerMutationService`, `FaturaIngestionService`,
`GastosFixosService`) rodem sobre o Notion em produção ou sobre adapters in-memory
em testes sem acoplamento a JSON cru do Notion.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any, Protocol, runtime_checkable

from financas.domain.models import (
    CartaoConfig,
    ChaveIdempotencia,
    ChaveParcialTransacao,
    GastoFixo,
    LancamentoTransacao,
    Pessoa,
    VinculoGastoFixo,
)


@runtime_checkable
class CatalogoStore(Protocol):
    def id_categoria(self, nome: str) -> str: ...

    def nome_categoria_por_id(self, page_id: str) -> str: ...

    def obter_configuracao_cartoes(
        self, fallback: dict[str, CartaoConfig] | None = None
    ) -> dict[str, CartaoConfig]: ...


@runtime_checkable
class MesesStore(Protocol):
    def garantir_mes(self, ano: int, mes: int) -> tuple[str, bool]: ...

    def id_mes(self, label: str) -> str: ...

    def obter_resumo_mes(self, mes_label: str) -> dict[str, Decimal]: ...


@runtime_checkable
class PessoasStore(Protocol):
    def listar_todas(self) -> list[Pessoa]: ...

    def resolver_nome_pessoa(self, termo: str) -> str | None: ...


@runtime_checkable
class GastosFixosStore(Protocol):
    def listar_ativos(self) -> list[GastoFixo]: ...


@runtime_checkable
class ParcelasStore(Protocol):
    def garantir_parcela(self, lancamento: LancamentoTransacao) -> str | None: ...


@runtime_checkable
class TransacoesStore(Protocol):
    def chaves_existentes_no_mes(
        self, mes_competencia: str
    ) -> dict[ChaveIdempotencia, str]: ...

    def vincular_gasto_fixo_existente(
        self, transacao_page_id: str, item: LancamentoTransacao
    ) -> None: ...

    def buscar_orfas_sem_mes(self) -> dict[ChaveParcialTransacao, str]: ...

    def buscar_parceladas_por_chave_parcial(self) -> dict[ChaveParcialTransacao, str]: ...

    def vincular_mes(self, page_id: str, mes_competencia: str) -> None: ...

    def buscar_vinculos_gasto_fixo_no_mes(
        self, mes_competencia: str
    ) -> dict[str, VinculoGastoFixo]: ...

    def atualizar_data_previsto(self, transacao_page_id: str, nova_data: date) -> None: ...

    def marcar_como_realizado(self, transacao_page_id: str) -> None: ...

    def excluir_lancamento(self, transacao_page_id: str) -> None: ...

    def preencher_nome_fatura(self, transacao_page_id: str, nome_fatura: str) -> None: ...

    def buscar_previsto_por_nome(self, termo: str) -> dict[str, Any] | None: ...

    def conciliar_previsto_para_realizado(
        self,
        transacao_page_id: str,
        valor_real: Decimal,
        data_real: date,
        valor_a_receber: Decimal | None = None,
        pessoa: str | None = None,
    ) -> None: ...

    def atualizar_metadados_terceiro(
        self,
        transacao_page_id: str,
        pessoa: str,
        valor_a_receber: Decimal,
        categoria: str | None = None,
        uso_dinheiro: str | None = None,
        mes_competencia: str | None = None,
    ) -> None: ...

    def criar_lancamento(self, lancamento: LancamentoTransacao) -> str: ...


@runtime_checkable
class LedgerStore(Protocol):
    """Seam agregado atendido por `NotionRepositories` (produção) e `InMemoryLedgerStore` (testes)."""

    catalogo: CatalogoStore
    meses: MesesStore
    pessoas: PessoasStore | None
    gastos_fixos: GastosFixosStore
    transacoes: TransacoesStore
    parcelas: ParcelasStore | None
